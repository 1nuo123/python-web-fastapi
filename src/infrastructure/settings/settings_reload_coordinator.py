"""
配置重载协调器基础设施模块。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from http import HTTPStatus
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from src.core.exception_contract.error_code_catalog_contract import CoreErrorCode
from src.core.exception_contract.http_fault_contract import HttpFaultException
from src.infrastructure.logging.app_logger_factory import AppLoggerFactory
from src.infrastructure.settings.app_settings_loader import (
    AppSettingsLoader,
)
from src.infrastructure.settings.application_settings import (
    AppEnvironment,
    ApplicationSettings,
)
from src.infrastructure.settings.raw_application_settings import SettingsOverrideMapping
from src.infrastructure.settings.settings_apply_contract import SettingsApplyResultPayload
from src.infrastructure.settings.settings_identity import (
    SettingsIdentity,
    SettingsSerializableValue,
    identify_settings,
    normalize_settings,
)
from src.infrastructure.settings.settings_mapping_merger import SettingsMappingMerger
from src.infrastructure.settings.settings_snapshot_store import (
    SettingsSnapshot,
    SettingsSnapshotStore,
    SettingsStateHolder,
)

RELOAD_SCHEMA_VERSION = "1.0"
RELOAD_CANDIDATE_KIND = "reload_candidate"
RELOAD_RESULT_KIND = "reload_result"
CANDIDATE_VERSION_LENGTH = 12
RELOAD_FORBIDDEN_PREFIXES: Final[tuple[str, ...]] = ("app.environment", "app.reload")
RELOAD_CANDIDATE_CONFLICT_MESSAGE: Final = "候选配置或当前基线版本已变化，请重新读取候选。"
_MISSING: Final = object()
SettingsFlatValue = SettingsSerializableValue


class ReloadCandidatePayload(BaseModel):
    """
    重载候选 Pydantic 模型。
    """

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(default=RELOAD_CANDIDATE_KIND)
    schema_version: str = Field(default=RELOAD_SCHEMA_VERSION)
    candidate_version: str
    digest: str
    active_version: str | None = None


class ReloadResultPayload(BaseModel):
    """
    重载结果 Pydantic 模型。
    """

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(default=RELOAD_RESULT_KIND)
    schema_version: str = Field(default=RELOAD_SCHEMA_VERSION)
    success: bool
    rolled_back: bool
    reason: str | None
    candidate_version: str | None = None
    restored_resources: list[str] = Field(default_factory=list)
    active_snapshot_id: str | None = None


class SettingsReloadCoordinator:
    """
    配置重载协调器，负责串联候选构建、CAS 校验、应用与快照推进。
    """

    def __init__(
        self,
        *,
        settings_loader: AppSettingsLoader,
        settings_holder: SettingsStateHolder,
        snapshot_store: SettingsSnapshotStore,
        logger_factory: AppLoggerFactory,
        logger: logging.Logger,
        on_settings_applied: Callable[[ApplicationSettings], SettingsApplyResultPayload],
        baseline_overrides: SettingsOverrideMapping | None = None,
        reload_lock: threading.RLock | None = None,
        codex_policy_reload_registrar: (
            Callable[[Callable[[ApplicationSettings], None]], None] | None
        ) = None,
    ) -> None:
        """
        初始化配置重载协调器。
        """

        self._settings_loader = settings_loader
        self._settings_holder = settings_holder
        self._snapshot_store = snapshot_store
        self._logger_factory = logger_factory
        self._logger = logger
        self._on_settings_applied = on_settings_applied
        self._baseline_overrides = baseline_overrides
        self._settings_mapping_merger = SettingsMappingMerger()
        self._reload_lock = reload_lock or threading.RLock()
        self._codex_policy_reload_registrar = codex_policy_reload_registrar
        self._local_codex_policy_reload_callbacks: list[
            Callable[[ApplicationSettings], None]
        ] = []

    def register_codex_policy_reload_callback(
        self,
        callback: Callable[[ApplicationSettings], None],
    ) -> None:
        """注册配置热更新提交后的回调钩子（供团队 2 Codex 策略/发布目录热更挂载）。"""

        if self._codex_policy_reload_registrar is not None:
            self._codex_policy_reload_registrar(callback)
            return
        with self._reload_lock:
            if callback not in self._local_codex_policy_reload_callbacks:
                self._local_codex_policy_reload_callbacks.append(callback)

    def on_codex_policy_reloaded(self, new_settings: ApplicationSettings) -> None:
        """触发本地挂载的 Codex 策略热更新回调。"""

        with self._reload_lock:
            callbacks = list(self._local_codex_policy_reload_callbacks)
        for callback in callbacks:
            try:
                callback(new_settings)
            except Exception as exc:
                self._logger.warning(
                    "Codex 策略热更新回调执行失败，已隔离异常：callback=%s error_type=%s",
                    getattr(callback, "__qualname__", repr(callback)),
                    type(exc).__name__,
                )

    def build_candidate(self, environment: AppEnvironment) -> ReloadCandidatePayload:
        """
        构建候选配置快照与当前生效基线版本。
        """

        with self._reload_lock:
            candidate_settings = self._load_candidate_settings(
                environment=environment,
                overrides=None,
            )
            identity = identify_settings(candidate_settings)
            active_version = self._read_current_active_version()
            return ReloadCandidatePayload(
                candidate_version=identity.candidate_version,
                digest=identity.full_digest,
                active_version=active_version,
            )

    def reload(
        self,
        environment: AppEnvironment,
        *,
        expected_digest: str | None = None,
        expected_active_version: str | None = None,
    ) -> ReloadResultPayload:
        """
        在统一重载锁内单次加载候选、执行 CAS 核对并应用重载。
        """

        with self._reload_lock:
            candidate_settings = self._load_candidate_settings(
                environment=environment,
                overrides=None,
            )
            identity = identify_settings(candidate_settings)
            current_active_version = self._read_current_active_version()
            if expected_digest is not None and expected_digest != identity.full_digest:
                raise HttpFaultException(
                    status_code=HTTPStatus.CONFLICT,
                    error_code=CoreErrorCode.STATE_CONFLICT,
                    message=RELOAD_CANDIDATE_CONFLICT_MESSAGE,
                )
            if (
                expected_active_version is not None
                and expected_active_version != current_active_version
            ):
                raise HttpFaultException(
                    status_code=HTTPStatus.CONFLICT,
                    error_code=CoreErrorCode.STATE_CONFLICT,
                    message=RELOAD_CANDIDATE_CONFLICT_MESSAGE,
                )
            return self._apply_candidate(
                candidate_settings,
                identity=identity,
            )

    def reload_from_mapping(
        self,
        *,
        environment: AppEnvironment,
        overrides: SettingsOverrideMapping,
    ) -> ReloadResultPayload:
        """
        基于覆盖映射执行重载。
        """

        with self._reload_lock:
            candidate_settings = self._load_candidate_settings(
                environment=environment,
                overrides=overrides,
            )
            return self._apply_candidate(candidate_settings)

    def _read_current_active_version(self) -> str:
        latest_snapshot = self._snapshot_store.load_latest()
        if latest_snapshot is not None:
            return latest_snapshot.version_id
        return identify_settings(self._settings_holder.current_settings).candidate_version

    def _load_candidate_settings(
        self,
        *,
        environment: AppEnvironment,
        overrides: SettingsOverrideMapping | None,
    ) -> ApplicationSettings:
        """
        加载候选配置，并保留启动阶段的显式覆盖。
        """

        merged_overrides = self._merge_baseline_overrides(overrides)
        if merged_overrides is None:
            return self._settings_loader.load_for_environment(environment)
        return self._settings_loader.load_from_mapping(
            environment=environment,
            overrides=merged_overrides,
        )

    def _merge_baseline_overrides(
        self,
        overrides: SettingsOverrideMapping | None,
    ) -> SettingsOverrideMapping | None:
        if self._baseline_overrides is None:
            return overrides
        if overrides is None:
            return self._settings_mapping_merger.merge(self._baseline_overrides, {})
        return self._settings_mapping_merger.merge(self._baseline_overrides, overrides)

    def initialize_snapshot(self) -> None:
        """
        初始化成功快照。
        """

        with self._reload_lock:
            current_settings = self._settings_holder.current_settings
            identity = identify_settings(current_settings)
            self._snapshot_store.save(
                SettingsSnapshot(
                    version_id=identity.candidate_version,
                    digest=identity.full_digest,
                    settings=current_settings.model_copy(deep=True),
                )
            )

    def _apply_candidate(
        self,
        candidate_settings: ApplicationSettings,
        *,
        identity: SettingsIdentity | None = None,
    ) -> ReloadResultPayload:
        """
        应用候选。
        """

        current_settings = self._settings_holder.current_settings
        resolved_identity = identity or identify_settings(candidate_settings)
        candidate_digest = resolved_identity.full_digest
        candidate_version = resolved_identity.candidate_version
        # 热更新先做“绝对禁止”校验，再做“需重启后生效”校验，避免配置进入半生效状态。
        changed_paths = self._collect_changed_paths(
            current_settings=current_settings,
            candidate_settings=candidate_settings,
        )
        unsafe_changes = [path for path in changed_paths if self._is_reload_forbidden_path(path)]
        if unsafe_changes:
            reason = f"以下配置不允许热更新：{','.join(unsafe_changes)}。"
            self._logger.warning("拒绝热更新：%s", reason)
            return ReloadResultPayload(
                success=False,
                rolled_back=False,
                reason=reason,
                candidate_version=candidate_version,
            )
        allowed_paths = set(current_settings.app.reload.hot_reload_allowed)
        restricted_changes = [
            path for path in changed_paths if not self._is_hot_reload_allowed_path(path, allowed_paths)
        ]
        if restricted_changes:
            reason = f"以下配置必须重启后生效：{','.join(restricted_changes)}。"
            self._logger.warning("拒绝热更新：%s", reason)
            return ReloadResultPayload(
                success=False,
                rolled_back=False,
                reason=reason,
                candidate_version=candidate_version,
            )

        apply_result = self._on_settings_applied(candidate_settings)
        if apply_result.success:
            latest_snapshot = self._snapshot_store.load_latest()
            if latest_snapshot is None or latest_snapshot.digest != candidate_digest:
                self._snapshot_store.save(
                    SettingsSnapshot(
                        version_id=candidate_version,
                        digest=candidate_digest,
                        settings=candidate_settings.model_copy(deep=True),
                    )
                )
            if self._codex_policy_reload_registrar is None:
                self.on_codex_policy_reloaded(candidate_settings)
            self._logger.info("配置热更新成功，版本：%s", candidate_version)
            return ReloadResultPayload(
                success=True,
                rolled_back=False,
                reason=None,
                candidate_version=candidate_version,
                restored_resources=[],
                active_snapshot_id=apply_result.active_snapshot_id,
            )

        latest_snapshot = self._snapshot_store.load_latest()
        if self._settings_holder.current_settings is not current_settings:
            self._settings_holder.current_settings = current_settings
        failure_reason = apply_result.failure_reason or CoreErrorCode.RELOAD_FAILED
        self._logger.error("配置热更新失败并已回滚：%s", failure_reason)
        return ReloadResultPayload(
            success=False,
            rolled_back=apply_result.rolled_back,
            reason=f"{CoreErrorCode.RELOAD_FAILED}:{failure_reason}",
            candidate_version=candidate_version,
            restored_resources=apply_result.restored_resources,
            active_snapshot_id=(
                latest_snapshot.version_id if latest_snapshot is not None else None
            ),
        )

    def _collect_changed_paths(
        self,
        *,
        current_settings: ApplicationSettings,
        candidate_settings: ApplicationSettings,
    ) -> list[str]:
        """取新旧扁平配置路径并集进行差异比对。"""

        current_flatten = self._flatten_model("", self._serialize_settings(current_settings))
        candidate_flatten = self._flatten_model(
            "",
            self._serialize_settings(candidate_settings),
        )
        all_paths = sorted(current_flatten.keys() | candidate_flatten.keys())
        return [
            path
            for path in all_paths
            if current_flatten.get(path, _MISSING) != candidate_flatten.get(path, _MISSING)
        ]

    def _is_reload_forbidden_path(self, path: str) -> bool:
        return any(
            path == prefix or path.startswith(f"{prefix}.")
            for prefix in RELOAD_FORBIDDEN_PREFIXES
        )

    def _is_hot_reload_allowed_path(self, path: str, allowed_paths: set[str]) -> bool:
        return path in allowed_paths or any(
            path.startswith(f"{allowed}.") for allowed in allowed_paths
        )

    def _flatten_model(
        self,
        parent_path: str,
        value: SettingsSerializableValue,
    ) -> dict[str, SettingsFlatValue]:
        """
        展平模型。
        """

        if not isinstance(value, dict) or len(value) == 0:
            return {parent_path.strip("."): value}
        flattened: dict[str, SettingsFlatValue] = {}
        for child_key, child_value in value.items():
            child_path = f"{parent_path}.{child_key}" if parent_path else child_key
            flattened.update(self._flatten_model(child_path, child_value))
        return flattened

    def _serialize_settings(
        self,
        settings: ApplicationSettings,
    ) -> dict[str, SettingsSerializableValue]:
        """Compatibility helper for change detection; identity owns normalization."""

        return normalize_settings(settings)
