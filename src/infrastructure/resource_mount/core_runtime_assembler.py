"""核心运行时共享装配器模块（Web 与 TaskWorker 共用核心资源装配边界）。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from src.infrastructure.fastapi_otel_bridge import FastApiOtelBridge
from src.infrastructure.logging.app_logger_factory import AppLoggerFactory
from src.infrastructure.persistence.database_engine_factory_contract import (
    DatabaseEngineFactory,
)
from src.infrastructure.settings.app_settings_loader import AppSettingsLoader
from src.infrastructure.settings.application_settings import (
    AppEnvironment,
    ApplicationSettings,
)
from src.infrastructure.settings.raw_application_settings import SettingsOverrideMapping
from src.infrastructure.settings.settings_snapshot_store import SettingsStateHolder
from src.infrastructure.shared_resource_mount import SharedResourceMount
from src.infrastructure.task.task_registration_registry import (
    BaseModelTaskBinding,
    TaskRegistrationRegistry,
)


class TaskBindingProviderProtocol(Protocol):
    """任务绑定提供器最小协议。"""

    def build(self) -> list[BaseModelTaskBinding]:
        """构建显式任务绑定集合。"""


@dataclass(frozen=True, slots=True)
class TaskBindingSource:
    """
    任务绑定来源。

    :ivar bindings: 已解析的任务绑定集合。
    :vartype bindings: list[BaseModelTaskBinding]
    :ivar strict: 是否按显式绑定严格校验未声明任务。
    :vartype strict: bool
    """

    bindings: list[BaseModelTaskBinding]
    strict: bool


@dataclass(frozen=True, slots=True)
class CoreRuntimeBundle:
    """核心运行时装配结果包（不含 FastAPI 路由与 CodexControlRuntime）。"""

    settings_loader: AppSettingsLoader
    settings: ApplicationSettings
    settings_holder: SettingsStateHolder
    logger_factory: AppLoggerFactory
    logger: logging.Logger
    telemetry_bridge: FastApiOtelBridge
    resource_mount: SharedResourceMount


class CoreRuntimeAssembler:
    """Web 与 TaskWorker 共用的核心资源装配器。"""

    def assemble(
        self,
        *,
        environment: AppEnvironment | None = None,
        config_root: str | Path = "config",
        settings_overrides: SettingsOverrideMapping | None = None,
        task_bindings: list[BaseModelTaskBinding] | None = None,
        task_binding_provider: TaskBindingProviderProtocol | None = None,
        database_engine_factory: DatabaseEngineFactory | None = None,
    ) -> CoreRuntimeBundle:
        """加载配置并装配核心共享资源挂载点（DB/Cache/KeyMgmt/Logging/MessageBus/Task）。"""

        settings_loader = AppSettingsLoader(config_root)
        settings = self._load_settings(
            settings_loader=settings_loader,
            environment=environment,
            settings_overrides=settings_overrides,
        )
        logger_factory = AppLoggerFactory()
        logger = logger_factory.build(settings)
        settings_holder = SettingsStateHolder(current_settings=settings)
        telemetry_bridge = FastApiOtelBridge(settings.runtime.otel)
        resource_mount = SharedResourceMount(
            settings_holder=settings_holder,
            logger=logger,
            logger_factory=logger_factory,
            telemetry_bridge=telemetry_bridge,
            database_engine_factory=database_engine_factory,
        )
        binding_source = self._resolve_task_bindings(
            task_bindings=task_bindings,
            task_binding_provider=task_binding_provider,
        )
        self._register_task_bindings(
            resource_mount=resource_mount,
            registration_registry=resource_mount.get_task_registration_registry(),
            binding_source=binding_source,
        )
        return CoreRuntimeBundle(
            settings_loader=settings_loader,
            settings=settings,
            settings_holder=settings_holder,
            logger_factory=logger_factory,
            logger=logger,
            telemetry_bridge=telemetry_bridge,
            resource_mount=resource_mount,
        )

    def _load_settings(
        self,
        *,
        settings_loader: AppSettingsLoader,
        environment: AppEnvironment | None,
        settings_overrides: SettingsOverrideMapping | None,
    ) -> ApplicationSettings:
        """加载应用配置。"""

        if settings_overrides is not None:
            if environment is None:
                raise ValueError("使用 settings_overrides 时必须显式提供 environment。")
            return settings_loader.load_from_mapping(
                environment=environment,
                overrides=settings_overrides,
            )
        if environment is not None:
            return settings_loader.load_for_environment(environment)
        return settings_loader.load()

    def _resolve_task_bindings(
        self,
        *,
        task_bindings: list[BaseModelTaskBinding] | None,
        task_binding_provider: TaskBindingProviderProtocol | None,
    ) -> TaskBindingSource:
        """解析任务绑定集合。"""

        if task_bindings is not None:
            return TaskBindingSource(bindings=list(task_bindings), strict=True)
        if task_binding_provider is None:
            return TaskBindingSource(bindings=[], strict=False)
        return TaskBindingSource(bindings=task_binding_provider.build(), strict=False)

    def _register_task_bindings(
        self,
        *,
        resource_mount: SharedResourceMount,
        registration_registry: TaskRegistrationRegistry,
        binding_source: TaskBindingSource,
    ) -> None:
        """注册任务绑定。"""

        for binding in binding_source.bindings:
            if binding_source.strict:
                resource_mount.register_task_binding(binding)
                continue
            if not registration_registry.is_declared_job_kind(binding.job_kind):
                continue
            resource_mount.register_task_binding(binding)
