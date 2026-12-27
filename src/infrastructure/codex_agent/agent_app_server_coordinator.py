"""Agent App Server 子进程生命周期、契约求值钩子与代次围栏协调器。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from src.core.codex_contract.agent_connection_contract import AgentCommandAdmissionClosed
from src.core.codex_contract.app_server_jsonrpc_contract import AppServerRpcError
from src.core.codex_contract.app_server_used_contract import (
    APP_SERVER_TERMINAL_TURN_STATUSES as APP_SERVER_TERMINAL_TURN_STATUSES,
)
from src.core.codex_contract.app_server_used_contract import CodexCompatibilityState
from src.core.codex_contract.app_server_used_contract import (
    is_app_server_turn_terminal as is_app_server_turn_terminal,
)
from src.core.codex_contract.model_catalog_contract import CodexModelCatalog
from src.infrastructure.codex_agent.agent_configuration import CodexHostAgentSettings
from src.infrastructure.codex_agent.agent_connection_policy import AgentExecutionStopReason
from src.infrastructure.codex_agent.agent_execution_lease import AgentExecutionLease
from src.infrastructure.codex_agent.app_server_jsonrpc_client import (
    AppServerNotificationHandler,
    AppServerRequestHandler,
    AppServerWarningHandler,
)
from src.infrastructure.codex_agent.app_server_manifest_registry import AppServerManifestRegistry
from src.infrastructure.codex_agent.app_server_model_catalog import read_model_catalog
from src.infrastructure.codex_agent.app_server_process_supervisor import (
    AppServerIncompatibleError,
    AppServerProcessHandle,
    AppServerProcessSupervisor,
)
from src.infrastructure.codex_agent.app_server_protocol_adapter import AppServerProtocolAdapter


@dataclass(frozen=True, slots=True)
class AgentGenerationToken:
    """异步回调在入队或发起时捕获的不可变代次快照。"""

    connection_epoch: int | None
    app_server_instance_id: str | None
    lease_generation: int
    connection_serial: int = 0


@dataclass(slots=True)
class AgentGenerationFence:
    """唯一连接代次、App Server 进程代次与执行租约围栏。"""

    connection_epoch: int | None = None
    app_server_instance_id: str | None = None
    execution_lease: AgentExecutionLease = field(default_factory=AgentExecutionLease)
    _connection_serial: int = field(init=False, default=0)

    def capture_token(self) -> AgentGenerationToken:
        """捕获当前时刻的三元组代次令牌。"""

        return AgentGenerationToken(
            connection_epoch=self.connection_epoch,
            app_server_instance_id=self.app_server_instance_id,
            lease_generation=self.execution_lease.generation,
            connection_serial=self._connection_serial,
        )

    def accepts_token(self, token: AgentGenerationToken) -> bool:
        """控制端重启可能重用 epoch，同时检查本机连接序号与执行进程。"""

        return self.connection_epoch is not None and token == self.capture_token()

    def bind_connection(self, connection_epoch: int | None) -> None:
        """切换当前活动控制面连接代次。"""

        self._connection_serial += 1
        self.connection_epoch = connection_epoch

    def bind_app_server(self, app_server_instance_id: str | None) -> None:
        """切换当前活动 App Server 子进程代次。"""

        self.app_server_instance_id = app_server_instance_id

    def accepts_app_server_event(self, source_instance_id: str | None) -> bool:
        """校验子进程异步回调是否属于当前存活的 App Server 代次。"""

        return (
            source_instance_id is not None
            and self.app_server_instance_id is not None
            and source_instance_id == self.app_server_instance_id
        )

    def accepts_connection_callback(self, connection_epoch: int | None) -> bool:
        """校验控制面命令或回放回调是否属于当前存活的 WSS 连接代次。"""

        return (
            connection_epoch is not None
            and self.connection_epoch is not None
            and connection_epoch == self.connection_epoch
        )

    def require_command_admission(
        self,
        *,
        connection_epoch: int | None,
        execution_generation: int | None,
        connection_ready: bool,
        has_active_sender: bool,
    ) -> None:
        """原子校验连接准入、连接代次与执行租约代次。"""

        if (
            not connection_ready
            or not has_active_sender
            or not self.accepts_connection_callback(connection_epoch)
        ):
            raise AgentCommandAdmissionClosed("命令原连接已失去执行准入。")
        self.execution_lease.require(execution_generation)


AgentContractEvaluationHook = Callable[[AppServerProcessHandle | None, str | None], str | None]
AgentBoundedSubprotocolHook = Callable[[AppServerProcessHandle | None], bool]


class AgentAppServerCoordinator:
    """负责 App Server 子进程监督、CLI 入口变更探测、执行租约停机确认及扩展钩子。"""

    def __init__(
        self,
        *,
        settings: CodexHostAgentSettings,
        fence: AgentGenerationFence,
        notification_handler: AppServerNotificationHandler,
        request_handler: AppServerRequestHandler,
        warning_handler: AppServerWarningHandler,
        logger: logging.Logger,
        local_stderr_log_path: Path | None = None,
        manifest_registry: AppServerManifestRegistry | None = None,
        contract_evaluation_hook: AgentContractEvaluationHook | None = None,
        bounded_subprotocol_hook: AgentBoundedSubprotocolHook | None = None,
    ) -> None:
        self._settings = settings
        self._fence = fence
        self._logger = logger
        self._manifest_registry = manifest_registry or AppServerManifestRegistry()
        self._protocol_adapter = AppServerProtocolAdapter(manifest_registry=self._manifest_registry)
        self._supervisor = AppServerProcessSupervisor(
            manifest_registry=self._manifest_registry,
            codex_binary=settings.agent.codex_binary,
            minimum_codex_version=settings.protocol.minimum_codex_version,
            blocked_codex_versions=frozenset(settings.protocol.blocked_codex_versions),
            allow_experimental_api=settings.protocol.allow_experimental_api,
            state_dir=settings.agent.state_database.parent,
            max_line_bytes=settings.agent.max_app_server_line_bytes,
            notification_handler=notification_handler,
            request_handler=request_handler,
            warning_handler=warning_handler,
            logger=logger,
            host_id=str(settings.agent.host_id),
            local_stderr_log_path=local_stderr_log_path,
            on_instance_changed=self._fence.bind_app_server,
        )
        self._contract_evaluation_hook = contract_evaluation_hook
        self._bounded_subprotocol_hook = bounded_subprotocol_hook
        self._local_issue: str | None = None
        self._execution_cleanup_pending = False
        self._execution_paused = False
        self._stop_lock = asyncio.Lock()
        self._execution_stop_reason = AgentExecutionStopReason.LOCAL_SHUTDOWN
        self._model_catalog = CodexModelCatalog()
        self._model_catalog_instance: str | None = None

    @property
    def supervisor(self) -> AppServerProcessSupervisor:
        return self._supervisor

    @property
    def manifest_registry(self) -> AppServerManifestRegistry:
        return self._manifest_registry

    @property
    def protocol_adapter(self) -> AppServerProtocolAdapter:
        return self._protocol_adapter

    @property
    def current_handle(self) -> AppServerProcessHandle | None:
        return self._supervisor.current_handle

    @property
    def handle(self) -> AppServerProcessHandle:
        return self._supervisor.handle

    @property
    def observed_version(self) -> str | None:
        return self._supervisor.observed_version

    @property
    def local_issue(self) -> str | None:
        return self._local_issue

    def mark_policy_blocked(self) -> None:
        self._local_issue = self._supervisor.evaluation.degradation_reasons[0]

    def clear_local_issue(self) -> None:
        self._local_issue = None

    @property
    def execution_cleanup_pending(self) -> bool:
        return self._execution_cleanup_pending

    @property
    def execution_paused(self) -> bool:
        return self._execution_paused

    def mark_execution_paused(self, paused: bool) -> None:
        self._execution_paused = paused

    @property
    def execution_stop_reason(self) -> AgentExecutionStopReason:
        return self._execution_stop_reason

    @property
    def model_catalog(self) -> CodexModelCatalog:
        return self._model_catalog

    def set_contract_evaluation_hook(
        self,
        hook: AgentContractEvaluationHook | None,
    ) -> None:
        """为团队 2 TP2-3 预留 AppServerContractEvaluator 求值挂载点。"""

        self._contract_evaluation_hook = hook

    def set_bounded_subprotocol_hook(
        self,
        hook: AgentBoundedSubprotocolHook | None,
    ) -> None:
        """为团队 2 TP2-3 预留有界正文子协议协商判定挂载点。"""

        self._bounded_subprotocol_hook = hook

    def allows_bounded_content(self, handle: AppServerProcessHandle | None) -> bool:
        if not self._supervisor.evaluation.bounded_content_enabled:
            return False
        if self._bounded_subprotocol_hook is not None:
            return self._bounded_subprotocol_hook(handle)
        return bool(
            handle is not None
            and handle.profile is not None
            and handle.profile.detail.allow_experimental_api
        )

    def check_cli_entry_changed(self) -> bool:
        """安全检测本机 Codex CLI 入口签名是否变化。"""

        if self._supervisor.current_handle is None:
            return False
        try:
            return self._supervisor.entry_changed()
        except OSError:
            return True

    def _evaluate_compatibility_issue(
        self,
        handle: AppServerProcessHandle | None,
        observed_version: str | None,
    ) -> str | None:
        if self._contract_evaluation_hook is not None:
            return self._contract_evaluation_hook(handle, observed_version)
        result = self._supervisor.evaluation
        return (
            result.degradation_reasons[0]
            if result.state == CodexCompatibilityState.SAVED_DATA_ONLY
            and result.degradation_reasons
            else None
        )

    async def start_local_runtime(self) -> AppServerProcessHandle | None:
        """启动 App Server 子进程并绑定当前进程代次。"""

        try:
            handle = await self._supervisor.start()
        except AppServerIncompatibleError as exc:
            self._fence.bind_app_server(None)
            self._local_issue = self._evaluate_compatibility_issue(
                None,
                self._supervisor.observed_version,
            )
            self._logger.warning("本机执行暂不可用：%s", exc)
            return None
        except (OSError, RuntimeError, ValueError, AppServerRpcError) as exc:
            await self._supervisor.stop()
            self._fence.bind_app_server(None)
            self._local_issue = (
                "cli_not_found" if isinstance(exc, FileNotFoundError) else "app_server_start_failed"
            )
            self._logger.warning(
                "本机执行暂不可用：%s (%s)",
                self._local_issue,
                type(exc).__name__,
            )
            return None
        self._fence.bind_app_server(handle.instance_id)
        self._local_issue = self._evaluate_compatibility_issue(handle, handle.codex_version)
        self._protocol_adapter = AppServerProtocolAdapter(
            codex_version=handle.codex_version,
            manifest_registry=self._manifest_registry,
        )
        self._execution_paused = False
        return handle

    async def retry_local_runtime(self) -> None:
        """在后台等待 CLI 修复或版本更新后恢复 App Server。"""

        while True:
            await asyncio.sleep(30 if self._local_issue == "app_server_start_failed" else 3)
            if self._supervisor.observed_version and self._local_issue not in {
                "app_server_start_failed",
                "schema.generation_failed",
            }:
                try:
                    if not self._supervisor.entry_changed():
                        continue
                except OSError:
                    continue
            if await self.start_local_runtime() is not None:
                return

    async def ensure_healthy_handle(
        self,
        *,
        on_instance_replacing: Callable[[], Awaitable[None]],
    ) -> AppServerProcessHandle | None:
        """核验或重建本地 App Server 子进程代次。"""

        handle = self._supervisor.current_handle
        if handle is None and self._local_issue is None:
            handle = await self.start_local_runtime()
        if handle is not None and (
            handle.process.returncode is not None or not handle.client.running
        ):
            self._fence.bind_app_server(None)
            await on_instance_replacing()
            await self._supervisor.stop()
            handle = await self.start_local_runtime()
            self._execution_paused = False
        return handle

    async def refresh_model_catalog(
        self,
        handle: AppServerProcessHandle | None,
    ) -> CodexModelCatalog:
        """按当前 App Server 代次刷新可用模型目录。"""

        if "workspace.settings" not in self._supervisor.evaluation.allowed_commands:
            self._model_catalog = CodexModelCatalog()
            self._model_catalog_instance = None
            return self._model_catalog
        if (
            handle is not None
            and handle.profile is not None
            and (
                self._model_catalog_instance != handle.instance_id
                or self._model_catalog.state != "ready"
            )
        ):
            self._model_catalog = await read_model_catalog(handle.client)
            self._model_catalog_instance = handle.instance_id
        if handle is None or handle.profile is None:
            self._model_catalog = CodexModelCatalog()
            self._model_catalog_instance = None
        return self._model_catalog

    async def stop_execution(
        self,
        reason: AgentExecutionStopReason,
        *,
        cancel_queries: Callable[[], Awaitable[None]],
        clear_caches: Callable[[], None],
        record_stopped_lifecycle: Callable[[str], None],
    ) -> None:
        """关闭租约准入并等待整个子进程树确认停止。"""

        async with self._stop_lock:
            self._fence.execution_lease.disable()
            self._execution_paused = True
            self._fence.bind_app_server(None)
            await cancel_queries()
            if self._supervisor.current_handle is None and not self._execution_cleanup_pending:
                return
            clear_caches()
            self._execution_cleanup_pending = True
            self._execution_stop_reason = reason
            self._logger.warning("execution_stopping reason=%s", reason.value)
            await self._supervisor.stop()
            self._execution_cleanup_pending = False
            record_stopped_lifecycle(reason.value)
