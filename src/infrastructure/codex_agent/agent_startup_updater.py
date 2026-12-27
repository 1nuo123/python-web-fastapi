"""Agent 启动阶段的可信更新检查与健康门。"""

from __future__ import annotations

import hashlib
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from src.core.artifact_release_contract.artifact_contract import ArtifactActivationRecord
from src.core.codex_contract.agent_release_manifest_contract import (
    parse_agent_release_version,
)
from src.infrastructure.artifact_release.staging_store import finish_before_cancel
from src.infrastructure.codex_agent.agent_deployment_profile import AgentDeploymentProfile
from src.infrastructure.codex_agent.agent_executable_selector import WindowsAgentFileVersionReader
from src.infrastructure.codex_agent.agent_release_runtime import CodexAgentReleaseRuntime
from src.infrastructure.process.windows_subprocess_launcher import (
    WindowsCommandProcessExtension,
    WindowsSubprocessLauncher,
    WindowsSubprocessLogCategory,
    WindowsSubprocessRequest,
)


class AgentSecurityVersionBlocked(PermissionError):
    """当前版本低于已确认的安全下限且无法完成升级。"""


class AgentStartupUpdateState(StrEnum):
    """Agent 启动更新结果。"""

    CURRENT = "current"
    NOT_ELIGIBLE = "not_eligible"
    UPDATED = "updated"
    ROLLED_BACK = "rolled_back"


class AgentVersionPolicy:
    """比较冻结的三段数字版本。"""

    def is_older(self, current: str, target: str) -> bool:
        """判断当前版本是否低于目标版本。"""

        return self._parse(current) < self._parse(target)

    def newest(self, first: str, second: str) -> str:
        """Return the stricter of two security-floor versions."""

        return first if self._parse(first) >= self._parse(second) else second

    def _parse(self, value: str) -> tuple[int, int, int]:
        return parse_agent_release_version(value)


class CodexAgentUpdateHealthCheck:
    """使用新 Agent 执行 doctor，失败时触发原子回滚。"""

    def __init__(
        self,
        *,
        config_path: Path,
        bootstrap_path: Path,
        timeout_seconds: int,
        deployment_profile: AgentDeploymentProfile = AgentDeploymentProfile.PRODUCTION,
        subprocess_launcher: WindowsSubprocessLauncher | None = None,
    ) -> None:
        self._config_path = config_path
        self._bootstrap_path = bootstrap_path
        self._timeout_seconds = timeout_seconds
        self._deployment_profile = deployment_profile
        self._subprocess_launcher = subprocess_launcher or WindowsSubprocessLauncher()

    async def __call__(self, record: ArtifactActivationRecord) -> bool:
        """执行新版本脱敏诊断。"""

        if not await finish_before_cancel(lambda: self._matches_staged_executable(record)):
            return False
        completed = await self._subprocess_launcher.run_async(
            WindowsSubprocessRequest(
                argv=(
                    str(record.staged_path),
                    "--deployment-profile",
                    self._deployment_profile.value,
                    "--config",
                    str(self._config_path),
                    "--bootstrap",
                    str(self._bootstrap_path),
                    "doctor",
                    "--update-health-gate",
                ),
                timeout_seconds=self._timeout_seconds,
                extension=WindowsCommandProcessExtension(kill_tree_on_exit=True),
                log_category=WindowsSubprocessLogCategory.WINDOWS,
            )
        )
        return completed.return_code == 0

    @staticmethod
    def _matches_staged_executable(record: ArtifactActivationRecord) -> bool:
        path = record.staged_path
        if path.resolve(strict=True) != path:
            return False
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != record.identity.digest_sha256:
                return False
        return WindowsAgentFileVersionReader().read(path) == record.identity.version


class CodexAgentStartupUpdater:
    """在建立控制通道前执行灰度、最低版本和回滚策略。"""

    def __init__(
        self,
        *,
        runtime: CodexAgentReleaseRuntime,
        version_policy: AgentVersionPolicy,
    ) -> None:
        self._runtime = runtime
        self._version_policy = version_policy
        self._last_target_version: str | None = None

    @property
    def last_target_version(self) -> str | None:
        """Last manifest version inspected by this updater instance."""

        return self._last_target_version

    async def execute(
        self,
        *,
        current_version: str,
        minimum_security_version: str,
        host_id: UUID,
        health_check: CodexAgentUpdateHealthCheck,
    ) -> AgentStartupUpdateState:
        """检查并应用一个通过全部信任门的 Agent 更新。"""

        catalog = self._runtime.catalog
        minimum_security_version = catalog.store.minimum(minimum_security_version)
        current_is_blocked = self._version_policy.is_older(
            current_version,
            minimum_security_version,
        )
        try:
            detail = await catalog.read()
            self._last_target_version = detail.version
            effective_minimum = self._version_policy.newest(
                minimum_security_version,
                detail.minimum_security_version,
            )
            current_is_blocked = self._version_policy.is_older(
                current_version,
                effective_minimum,
            )
            if not detail.available or self._version_policy.is_older(
                catalog.settings.launcher_version, detail.minimum_launcher_version
            ):
                if current_is_blocked:
                    raise AgentSecurityVersionBlocked("当前 Agent 需要升级安装包。")
                return AgentStartupUpdateState.NOT_ELIGIBLE
            target_is_newer = self._version_policy.is_older(current_version, detail.version)
            if not target_is_newer:
                if current_is_blocked:
                    raise AgentSecurityVersionBlocked("当前Agent版本低于最低安全版本。")
                return AgentStartupUpdateState.CURRENT
            if catalog.store.failed_first_boot(detail.runtime_exe.sha256):
                if current_is_blocked:
                    raise AgentSecurityVersionBlocked("候选版本连续首启失败，需要更新安装包。")
                return AgentStartupUpdateState.ROLLED_BACK
            forced = current_is_blocked or (
                detail.forced
                and self._version_policy.is_older(
                    minimum_security_version, detail.minimum_security_version
                )
            )
            result = await self._runtime.coordinator.update_agent(
                version=detail.version,
                digest_sha256=detail.runtime_exe.sha256,
                target_url=str(detail.runtime_exe.url),
                rollout_percent=detail.rollout_percent,
                rollout_subject_digest=host_id.hex,
                forced=forced,
                health_check=health_check,
            )
        except Exception as exc:
            if current_is_blocked:
                raise AgentSecurityVersionBlocked(
                    "最低安全版本更新失败，Agent已停止连接。"
                ) from exc
            raise
        if result is None:
            return AgentStartupUpdateState.NOT_ELIGIBLE
        if result.failure_code is not None:
            if current_is_blocked:
                raise AgentSecurityVersionBlocked("最低安全版本健康检查失败，Agent已停止连接。")
            return AgentStartupUpdateState.ROLLED_BACK
        return AgentStartupUpdateState.UPDATED
