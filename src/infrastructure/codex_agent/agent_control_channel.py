"""Windows Agent 到 FastAPI 的主动出站 WSS 主链路（唯一租约与代次所有者）。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import ssl
import time
from collections import deque
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal, cast
from uuid import UUID, uuid4

from portalocker.exceptions import LockException
from pydantic import JsonValue

from src.application.ports.agent_connection_ticket_provider_port import (
    AgentConnectionTicketProviderPort,
)
from src.core.codex_contract.agent_connection_contract import AgentCommandAdmissionClosed
from src.core.codex_contract.agent_diagnostic_contract import (
    AgentDiagnosticCode,
    AgentDiagnosticEnvelope,
    AgentDiagnosticHeader,
    AgentLifecycleDiagnosticDetail,
)
from src.core.codex_contract.agent_protocol_contract import (
    CodexAgentCommand,
    CodexAgentCommandAck,
    CodexAgentCommandResult,
)
from src.core.codex_contract.agent_protocol_v2_contract import (
    AgentApprovalDisplaySummary,
    AgentBoundedHelloAckV2Detail,
    AgentCommandAckV2Detail,
    AgentCommandResultPayload,
    AgentCommandResultReference,
    AgentCommandResultV2Detail,
    AgentCommandV2Detail,
    AgentContractHelloAckV2Detail,
    AgentEventAckV2Detail,
    AgentExecutionLeaseV2Detail,
    AgentExecutionStoppedV2Detail,
    AgentHelloAckFields,
    AgentReplayRequestV2Detail,
    AgentThreadChangedEventDetail,
    AgentThreadReadCommandResult,
)
from src.core.codex_contract.agent_runtime_health_contract import (
    AgentDoctorCheckState,
    AgentRuntimeStatus,
)
from src.core.codex_contract.app_server_jsonrpc_contract import (
    AppServerMessageTooLargeError,
    AppServerRpcError,
    JsonRpcId,
)
from src.core.codex_contract.app_server_product_contract import (
    AppServerDiffChangedDetail,
    AppServerDiffItem,
    AppServerFileChange,
    AppServerItemChangedDetail,
    AppServerItemDeltaDetail,
    AppServerNoticeItem,
    AppServerPlanChangedDetail,
    AppServerProductNotificationDetail,
    AppServerThreadChangedDetail,
    AppServerThreadMetadataChangedDetail,
    AppServerThreadReadProductResult,
    AppServerTurnChangedDetail,
)
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerNotificationName,
)
from src.core.codex_contract.approval_contract import CodexApprovalDecision
from src.core.codex_contract.connection_session_contract import (
    CodexConnectionEnd,
    CodexConnectionEndKind,
    CodexConnectionFrame,
    CodexConnectionProtocolVersion,
    CodexConnectionSlowConsumerError,
    CodexOutboundFrameSenderPort,
)
from src.core.codex_contract.workspace_contract import (
    CodexWorkspaceExecutionPreferences,
    ProjectExecutionSettingsApply,
)
from src.domain.codex.agent_command_policy import (
    AgentAppServerSecurityPolicy,
    AgentCommandPolicy,
    read_upstream_identifiers,
)
from src.infrastructure.codex.agent_protocol_codec import (
    AgentCommandV2Mapper,
    AgentProtocolCodecRegistry,
)
from src.infrastructure.codex.codex_connection_session import CodexDuplexConnectionSession
from src.infrastructure.codex_agent.agent_app_server_coordinator import (
    APP_SERVER_TERMINAL_TURN_STATUSES,
    AgentAppServerCoordinator,
    AgentGenerationFence,
    AgentGenerationToken,
    is_app_server_turn_terminal,
)
from src.infrastructure.codex_agent.agent_approval_tracker import (
    AgentApprovalTracker,
    PendingAgentApproval,
)
from src.infrastructure.codex_agent.agent_command_executor import AgentCommandExecutor
from src.infrastructure.codex_agent.agent_command_journal import AgentCommandJournal
from src.infrastructure.codex_agent.agent_configuration import CodexHostAgentSettings
from src.infrastructure.codex_agent.agent_connection_policy import (
    AgentControlConnectionPolicy,
    AgentExecutionStopReason,
)
from src.infrastructure.codex_agent.agent_content_query_handler import AgentContentQueryHandler
from src.infrastructure.codex_agent.agent_content_reader import AgentContentReader
from src.infrastructure.codex_agent.agent_event_pipeline import (
    AgentEventCursorRegressionError,
    AgentEventPipeline,
)
from src.infrastructure.codex_agent.agent_execution_lease import AgentExecutionLease
from src.infrastructure.codex_agent.agent_execution_root_store import AgentExecutionRootStore
from src.infrastructure.codex_agent.agent_network_policy import AgentNetworkPolicy
from src.infrastructure.codex_agent.agent_query_scheduler import AgentQueryScheduler
from src.infrastructure.codex_agent.agent_runtime_status_store import AgentRuntimeStatusStore
from src.infrastructure.codex_agent.agent_secret_store import AgentSecretStorePort
from src.infrastructure.codex_agent.agent_snapshot_builder import AgentSnapshotBuilder
from src.infrastructure.codex_agent.agent_thread_history_capacity_registry import (
    AgentThreadHistoryCapacityRegistry,
)
from src.infrastructure.codex_agent.agent_thread_history_window_cache import (
    AgentThreadHistoryWindowCache,
)
from src.infrastructure.codex_agent.agent_workspace_registry import AgentWorkspaceRegistry
from src.infrastructure.codex_agent.agent_ws_session_runner import (
    DEFAULT_HANDSHAKE_WAIT_TIMEOUT_SECONDS,
    AgentWebSocketTransport,
    AgentWsSessionRunner,
)
from src.infrastructure.codex_agent.app_server_jsonrpc_client import AppServerProtocolWarning
from src.infrastructure.codex_agent.app_server_process_supervisor import (
    AppServerProcessHandle,
    current_app_server_event_instance_id,
)
from src.infrastructure.codex_agent.project_execution_settings import ProjectExecutionSettings
from src.infrastructure.worktree.git_worktree_adapter import GitWorktreeAdapter

AGENT_METADATA_REFRESH_DEBOUNCE_SECONDS: Final[float] = 0.2
AGENT_METADATA_REFRESH_TIMEOUT_SECONDS: Final[float] = 10.0
AGENT_WORKTREE_PRUNE_INTERVAL_SECONDS: Final[float] = 60.0
AGENT_JOURNAL_PRUNE_INTERVAL_SECONDS: Final[float] = 3_600.0
AGENT_JOURNAL_TERMINAL_RETENTION_SECONDS: Final[float] = 14.0 * 86_400.0

__all__ = [
    "APP_SERVER_TERMINAL_TURN_STATUSES",
    "AgentControlChannel",
    "AgentEventCursorRegressionError",
    "AgentGenerationFence",
    "AgentGenerationToken",
    "AgentWebSocketTransport",
    "PendingAgentApproval",
    "is_app_server_turn_terminal",
]


class AgentControlChannel:
    """保持 App Server 独立存活，作为唯一租约与代次所有者协调四个单职责组件。"""

    def __init__(
        self,
        *,
        settings: CodexHostAgentSettings,
        secret_store: AgentSecretStorePort,
        connection_ticket_provider: AgentConnectionTicketProviderPort | None,
        workspace_registry: AgentWorkspaceRegistry,
        journal: AgentCommandJournal,
        logger: logging.Logger,
        runtime_status_reader: Callable[[], AgentRuntimeStatus | None] | None = None,
        config_path: Path | None = None,
        network_policy: AgentNetworkPolicy | None = None,
        local_stderr_log_path: Path | None = None,
        on_first_boot: Callable[[bool], None] | None = None,
    ) -> None:
        if settings.protocol.agent_schema_version is not CodexConnectionProtocolVersion.V2:
            raise ValueError("Agent protocol v1线协议已退役，AgentControlChannel仅支持v2。")
        self._settings = settings
        self._attempt_id = str(uuid4())
        self._recovery_started_at: float | None = None
        self._execution = AgentExecutionLease()
        self._fence = AgentGenerationFence(execution_lease=self._execution)
        self._connection_ready = False
        self._continuity = False
        self._healthy_connection = False
        self._connected_at = 0.0
        self._connection_phase = "starting"
        self._command_queue: asyncio.Queue[
            tuple[CodexAgentCommand | AgentReplayRequestV2Detail, AgentGenerationToken]
        ] = asyncio.Queue(maxsize=settings.agent.writer_queue_capacity)
        self._status_event = asyncio.Event()
        self._pending_status: dict[str, object] | None = None
        self._connection_state = "starting"
        self._connection_reason: str | None = None
        self._execution_resolved: CodexWorkspaceExecutionPreferences | None = None
        self._project_execution = ProjectExecutionSettings(
            config_path or settings.agent.state_database.with_name("agent.toml")
        )
        self._network = network_policy or AgentNetworkPolicy(settings.agent)
        self._secret_store = secret_store
        self._connection_ticket_provider = connection_ticket_provider
        self._workspace_registry = workspace_registry
        state_directory = settings.agent.state_database.parent
        self._worktree_port = GitWorktreeAdapter(
            workspace_registry,
            state_directory=state_directory,
        )
        self._last_worktree_cleanup_at: float | None = None
        self._last_journal_prune_at: float | None = None
        self._execution_root_store = AgentExecutionRootStore.from_state_directory(state_directory)
        self._journal = journal
        self._logger = logger
        self._runtime_status_reader = runtime_status_reader
        self._bounded_content = False
        self._content_budgets = settings.agent.content_budgets.model_copy(
            update={"max_receive_message_bytes": settings.agent.max_control_message_bytes}
        )
        self._protocol_codec = AgentProtocolCodecRegistry()
        self._command_mapper = AgentCommandV2Mapper()
        self._shutdown_event = asyncio.Event()
        self._should_exit_for_update = False
        self._on_first_boot = on_first_boot
        self._update_waiting = False
        self._active_sender: CodexOutboundFrameSenderPort | None = None
        self._running_turns: set[str] = set()
        self._completed_turns: deque[str] = deque(maxlen=2000)
        self._refresh_process = asyncio.Event()
        self._command_active = False
        self._queries = AgentQueryScheduler()
        self._sending_query_rejection = False
        self._revocation_generation = 0
        self._hello_ack_event = asyncio.Event()
        self._metadata_refresh_tasks: dict[str, asyncio.Task[None]] = {}
        self._turn_reconcile_tasks: dict[str, asyncio.Task[None]] = {}
        self._history_capacity_registry = AgentThreadHistoryCapacityRegistry(
            max_source_bytes=settings.agent.max_app_server_line_bytes
        )
        self._history_window_cache = AgentThreadHistoryWindowCache()

        self._app_server_coordinator = AgentAppServerCoordinator(
            settings=settings,
            fence=self._fence,
            notification_handler=self._accept_app_server_notification,
            request_handler=self._accept_app_server_request,
            warning_handler=self._accept_protocol_warning,
            logger=logger,
            local_stderr_log_path=local_stderr_log_path,
        )
        self._event_pipeline = AgentEventPipeline(
            settings=settings,
            fence=self._fence,
            journal=journal,
            protocol_codec=self._protocol_codec,
            content_budgets=self._content_budgets,
            active_sender_getter=lambda: self._active_sender if self._connection_ready else None,
            logger=logger,
        )
        self._approval_tracker = AgentApprovalTracker(
            fence=self._fence,
            event_emitter=self._emit_approval_event,
            warning_emitter=self._emit_approval_warning,
            trusted_root_resolver=self._read_trusted_execution_root,
        )
        self._ws_runner = AgentWsSessionRunner(
            settings=settings,
            fence=self._fence,
            network_policy=self._network,
            connection_ticket_provider=connection_ticket_provider,
            logger=logger,
        )

    @property
    def generation_fence(self) -> AgentGenerationFence:
        return self._fence

    @property
    def app_server_coordinator(self) -> AgentAppServerCoordinator:
        return self._app_server_coordinator

    @property
    def event_pipeline(self) -> AgentEventPipeline:
        return self._event_pipeline

    @property
    def approval_tracker(self) -> AgentApprovalTracker:
        return self._approval_tracker

    @property
    def ws_session_runner(self) -> AgentWsSessionRunner:
        return self._ws_runner

    @property
    def should_exit_for_update(self) -> bool:
        """指示本次停机是否由空闲自更新门禁触发。"""

        return self._should_exit_for_update

    @property
    def _tls_context(self) -> ssl.SSLContext | None:
        return self._network.tls_context

    async def _emit_approval_event(self, detail: Any, source_instance_id: str) -> None:
        await self._event_pipeline.queue_v2_event(
            detail,
            source_instance_id=source_instance_id,
            allow_closing_instance=getattr(detail, "reason", None) == "instance_replaced",
        )

    async def _emit_approval_warning(
        self,
        warning: AppServerProtocolWarning,
        source_instance_id: str,
    ) -> None:
        await self._event_pipeline.record_protocol_warning(
            warning,
            handle=self._app_server_coordinator.current_handle,
            source_instance_id=source_instance_id,
        )

    async def _confirm_first_boot(self, *, online: bool) -> None:
        if self._on_first_boot is not None:
            await asyncio.to_thread(self._on_first_boot, online)
            self._on_first_boot = None

    async def _attempt_connection(self) -> None:
        self._connection_phase = "connecting"
        self._hello_ack_event.clear()
        self._healthy_connection = False
        await self._record_connection_state("connecting")
        if self._app_server_coordinator.execution_cleanup_pending:
            await asyncio.sleep(1)
            return
        handle = await self._app_server_coordinator.ensure_healthy_handle(
            on_instance_replacing=self._handle_local_instance_replacing
        )
        await self._run_connection(handle)

    async def run(self) -> None:
        """运行期监督执行许可、命令和维护；只有连接循环拥有网络重试。"""

        status_task = asyncio.create_task(self._publish_status())
        shutdown_task = asyncio.create_task(self._wait_for_shutdown())
        critical = (
            status_task,
            asyncio.create_task(self._watch_execution_lease()),
            asyncio.create_task(self._command_loop()),
            asyncio.create_task(self._maintenance_loop()),
        )
        try:
            await self._record_connection_state("starting")
            await self._app_server_coordinator.start_local_runtime()
            await self._ws_runner.run_reconnecting(
                attempt=self._attempt_connection,
                shutdown=shutdown_task,
                critical=critical,
                connection_phase=lambda: self._connection_phase,
                connection_healthy=lambda: self._healthy_connection,
                on_failure=lambda: self._confirm_first_boot(online=False),
                record_state=self._record_connection_state,
                stop_execution=self._stop_execution,
                exit_for_update=lambda: self._update_waiting and self.request_shutdown_if_idle(),
            )
        finally:
            self._connection_ready = False
            self._active_sender = None
            self._fence.bind_connection(None)
            try:
                await self._stop_execution(AgentExecutionStopReason.LOCAL_SHUTDOWN)
            finally:
                await self._event_pipeline.cancel_pending_flush()
                tasks = [
                    shutdown_task,
                    *critical,
                    *self._metadata_refresh_tasks.values(),
                    *self._turn_reconcile_tasks.values(),
                ]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await self._record_connection_state("stopped")
                try:
                    await asyncio.to_thread(
                        AgentRuntimeStatusStore(self._settings.agent.state_database).update,
                        self._pending_status or {},
                    )
                except (OSError, LockException):
                    self._logger.warning("最终连接状态暂时无法发布。")
                status_task.cancel()
                await asyncio.gather(status_task, return_exceptions=True)
                self._event_pipeline.close()
                self._history_window_cache.clear()
                self._approval_tracker.clear_all_caches()

    async def _handle_local_instance_replacing(self) -> None:
        pending = (*self._metadata_refresh_tasks.values(), *self._turn_reconcile_tasks.values())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
            # Cancellation before a coroutine starts does not execute its finally block.
            for tasks in (self._metadata_refresh_tasks, self._turn_reconcile_tasks):
                for key, task in tuple(tasks.items()):
                    if task.done():
                        tasks.pop(key, None)
        self._history_window_cache.clear()
        self._running_turns.clear()
        self._completed_turns.clear()
        await self._approval_tracker.close_all_for_instance_replacement()

    async def _stop_execution(self, reason: AgentExecutionStopReason) -> None:
        self._connection_ready = False
        await self._app_server_coordinator.stop_execution(
            reason,
            cancel_queries=self._queries.cancel_all,
            clear_caches=self._history_window_cache.clear,
            record_stopped_lifecycle=lambda reason_value: self._record_lifecycle(
                "agent.execution.stopped",
                reason_value,
                duration_seconds=0,
                preserved=False,
            ),
        )
        await self._handle_local_instance_replacing()

    async def _watch_execution_lease(self) -> None:
        while not self._shutdown_event.is_set():
            await asyncio.sleep(1)
            if self._shutdown_event.is_set():
                return
            if self._app_server_coordinator.execution_cleanup_pending or (
                self._execution.enabled and not self._execution.valid
            ):
                try:
                    await self._stop_execution(
                        self._app_server_coordinator.execution_stop_reason
                        if self._app_server_coordinator.execution_cleanup_pending
                        else AgentExecutionStopReason.LEASE_EXPIRED
                    )
                except (OSError, TimeoutError):
                    self._logger.exception("execution_stop_unconfirmed; admission remains closed")
                await self._record_connection_state("blocked", "execution_lease_expired")
            elif (
                isinstance(self._active_sender, CodexDuplexConnectionSession)
                and self._execution.valid
                and asyncio.get_running_loop().time()
                - max(self._execution.last_response_at, self._connected_at)
                >= self._settings.agent.renewal_response_timeout_seconds
            ):
                self._active_sender.request_close(code=1012, reason="renewal_response_timeout")

    def _record_lifecycle(
        self,
        kind: Literal[
            "agent.connection.ended",
            "agent.connection.recovered",
            "agent.execution.stopped",
        ],
        reason: str,
        *,
        duration_seconds: float,
        preserved: bool,
    ) -> None:
        handle = self._app_server_coordinator.current_handle
        self._logger.info(
            AgentDiagnosticEnvelope(
                header=AgentDiagnosticHeader(
                    detail_kind=AgentDiagnosticCode(kind),
                    host_id=str(self._settings.agent.host_id),
                    app_server_instance_id=handle.instance_id if handle else "unavailable",
                    process_id=os.getpid(),
                    codex_version=(
                        handle.codex_version
                        if handle
                        else self._app_server_coordinator.observed_version
                    ),
                    occurred_at=datetime.now(UTC),
                ),
                detail=AgentLifecycleDiagnosticDetail(
                    kind=kind,
                    attempt_id=self._attempt_id,
                    epoch=self._fence.connection_epoch,
                    phase=self._connection_phase,
                    reason_code=reason,
                    duration_seconds=duration_seconds,
                    remaining_lease_seconds=self._execution.remaining_seconds,
                    execution_preserved=preserved,
                ),
            ).to_log_line()
        )

    async def _record_connection_state(self, state: str, reason: str | None = None) -> None:
        self._connection_state, self._connection_reason = state, reason
        self._pending_status = {
            "connection_state": state,
            "connection_reason": reason,
            "connection_updated_at": datetime.now(UTC),
            "process_id": os.getpid(),
        }
        self._status_event.set()

    async def _publish_status(self) -> None:
        store = AgentRuntimeStatusStore(self._settings.agent.state_database)
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(
                    self._status_event.wait(),
                    self._settings.agent.heartbeat_seconds,
                )
            except TimeoutError:
                await self._record_connection_state(
                    self._connection_state,
                    self._connection_reason,
                )
            self._status_event.clear()
            updates, self._pending_status = self._pending_status, None
            if updates is not None:
                try:
                    await asyncio.to_thread(store.update, updates)
                except (OSError, LockException):
                    self._logger.warning("本机连接状态暂时无法发布。", exc_info=True)

    async def _maintenance_loop(self) -> None:
        while not self._shutdown_event.is_set():
            await asyncio.sleep(self._settings.agent.heartbeat_seconds)
            if self._is_idle() and self._app_server_coordinator.check_cli_entry_changed():
                self._connection_ready = False
                self._refresh_process.set()
            loop_now = asyncio.get_running_loop().time()
            if self._execution.valid and (
                self._last_worktree_cleanup_at is None
                or loop_now - self._last_worktree_cleanup_at
                >= AGENT_WORKTREE_PRUNE_INTERVAL_SECONDS
            ):
                self._last_worktree_cleanup_at = loop_now
                for workspace in self._workspace_registry.list_workspaces():
                    if (workspace.root / ".git").exists():
                        try:
                            await asyncio.to_thread(self._worktree_port.prune, workspace.key)
                        except (OSError, RuntimeError, ValueError):
                            self._logger.warning(
                                "隔离工作树清理未完成：workspace=%s",
                                workspace.key,
                            )
            if (
                self._last_journal_prune_at is None
                or loop_now - self._last_journal_prune_at >= AGENT_JOURNAL_PRUNE_INTERVAL_SECONDS
            ):
                self._last_journal_prune_at = loop_now
                try:
                    self._journal.prune_terminal_before(
                        cutoff_epoch=time.time() - AGENT_JOURNAL_TERMINAL_RETENTION_SECONDS
                    )
                except Exception:
                    self._logger.warning("命令账本终态历史清理未完成。", exc_info=True)
            await self._approval_tracker.expire_overdue()

    async def _wait_for_shutdown(self) -> None:
        await self._shutdown_event.wait()

    def request_shutdown(self) -> None:
        """请求停止新连接与新命令。"""

        self._shutdown_event.set()

    def request_shutdown_if_idle(self) -> bool:
        """同一事件循环原子关闭准入，更新不能切断 turn、命令或审批。"""

        if not self.is_idle_for_update():
            return False
        self._should_exit_for_update = True
        self._connection_ready = False
        self.request_shutdown()
        return True

    def is_idle_for_update(self) -> bool:
        """为自更新健康切换提供统一空闲裁决入口。"""

        return self._is_idle()

    async def wait_until_idle_for_update(
        self,
        *,
        poll_interval_seconds: float | None = None,
    ) -> bool:
        """轮询等待通道进入空闲边界并原子关闭准入以执行更新退出。"""

        interval = (
            poll_interval_seconds
            if poll_interval_seconds is not None and poll_interval_seconds > 0
            else float(self._settings.agent.heartbeat_seconds)
        )
        self._update_waiting = True
        while not self._shutdown_event.is_set():
            if self.request_shutdown_if_idle():
                return True
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=interval)
            except TimeoutError:
                continue
        return self._should_exit_for_update

    def _is_idle(self) -> bool:
        disconnected = self._ws_runner.is_in_backoff or self._connection_phase in {
            "starting",
            "offline",
        }
        return (
            not self._ws_runner.is_handshaking
            and (self._hello_ack_event.is_set() or disconnected)
            and not self._app_server_coordinator.execution_cleanup_pending
            and not self._command_active
            and not self._queries.active
            and not self._sending_query_rejection
            and not any(not task.done() for task in self._metadata_refresh_tasks.values())
            and not any(not task.done() for task in self._turn_reconcile_tasks.values())
            and not self._running_turns
            and not self._approval_tracker.has_pending
            and self._command_queue.empty()
        )

    def _raise_if_connection_closed_unexpectedly(self) -> None:
        AgentWsSessionRunner.raise_if_connection_closed_unexpectedly(self._shutdown_event)

    async def _wait_for_hello_ack(
        self,
        session_task: asyncio.Task[Any],
    ) -> None:
        await self._wait_for_session_event(self._hello_ack_event, session_task)

    async def _wait_for_session_event(
        self,
        event: asyncio.Event,
        session_task: asyncio.Task[Any],
    ) -> None:
        timeout_seconds = (
            float(self._settings.agent.handshake_timeout_seconds)
            if hasattr(self, "_settings")
            else DEFAULT_HANDSHAKE_WAIT_TIMEOUT_SECONDS
        )
        phase = getattr(self, "_connection_phase", "handshake")
        await AgentWsSessionRunner.wait_for_session_event(
            event,
            session_task,
            timeout_seconds=timeout_seconds,
            phase=phase,
        )

    async def _require_active_session(
        self,
        session_task: asyncio.Task[Any],
    ) -> None:
        await AgentWsSessionRunner.require_active_session(session_task)

    async def _run_connection(self, handle: AppServerProcessHandle | None) -> None:
        self._attempt_id = str(uuid4())
        self._connection_ready = False
        self._execution.begin_connection()
        self._history_window_cache.clear()
        model_catalog = await self._app_server_coordinator.refresh_model_catalog(handle)
        async with asyncio.timeout(
            self._settings.agent.connection_attempt_timeout_seconds
        ) as setup_budget:
            async with self._ws_runner.open_session(
                attempt_id=self._attempt_id,
                allow_bounded_content=self._app_server_coordinator.allows_bounded_content(handle),
                inbound_handler=self._handle_control_frame,
                on_phase_change=self._set_connection_phase,
            ) as negotiated:
                self._bounded_content = negotiated.bounded_content
                self._content_budgets = negotiated.content_budgets
                self._protocol_codec = negotiated.protocol_codec
                self._event_pipeline.update_connection_negotiation(
                    protocol_codec=self._protocol_codec,
                    content_budgets=self._content_budgets,
                )
                if (
                    self._continuity
                    and not negotiated.continuity_negotiated
                    and self._execution.valid
                ):
                    await self._stop_execution(AgentExecutionStopReason.EXECUTION_FAILED)
                    self._continuity = False
                    raise ConnectionError("控制面未协商执行连续性，按保守方式重建执行进程。")
                self._continuity = negotiated.continuity_negotiated
                self._connected_at = negotiated.connected_at
                session = negotiated.session
                self._fence.bind_connection(None)
                self._active_sender = session
                session_task = asyncio.create_task(session.run(shutdown_event=self._shutdown_event))
                heartbeat_task: asyncio.Task[None] | None = None
                settings_task: asyncio.Task[None] | None = None
                process_task: asyncio.Task[Any] = asyncio.create_task(
                    handle.process.wait()
                    if handle
                    else self._app_server_coordinator.retry_local_runtime()
                )
                client_task = asyncio.create_task(
                    handle.client.wait_stopped() if handle else self._wait_for_shutdown()
                )
                self._refresh_process.clear()
                refresh_task: asyncio.Task[Any] = asyncio.create_task(self._refresh_process.wait())
                preserve = False
                failure_reason = "unexpected_failure"
                try:
                    await asyncio.sleep(0)
                    self._connection_phase = "hello"
                    self._ws_runner.set_handshaking(True)
                    try:
                        await self._require_active_session(session_task)
                        await session.send(
                            self._ws_runner.build_hello_frame(
                                protocol_codec=self._protocol_codec,
                                bounded_content=self._bounded_content,
                                content_budgets=self._content_budgets,
                                handle=handle,
                                observed_codex_version=self._app_server_coordinator.observed_version,
                                evaluation=self._app_server_coordinator.supervisor.evaluation,
                                model_catalog=model_catalog,
                                runtime_status=self._read_runtime_status(),
                                event_epoch=self._event_pipeline.event_epoch,
                            )
                        )
                        await self._wait_for_hello_ack(session_task)
                    finally:
                        self._ws_runner.set_handshaking(False)
                    heartbeat_task = asyncio.create_task(
                        self._ws_runner.heartbeat_loop(
                            handle=handle,
                            sender=session,
                            protocol_codec=self._protocol_codec,
                            revocation_generation_getter=lambda: self._revocation_generation,
                        )
                    )
                    self._connection_phase = "execution_authorization"
                    await self._wait_for_session_event(self._execution.ready, session_task)
                    setup_budget.reschedule(None)
                    executable = handle is not None and handle.profile is not None
                    if self._execution.valid and handle is not None and executable:
                        self._connection_phase = "snapshot"
                        await self._synchronize_snapshot(handle, session, session_task)
                        if not self._execution.valid or not self._fence.accepts_app_server_event(
                            handle.instance_id
                        ):
                            raise ConnectionError("快照同步期间本机执行代次已失效。")
                        self._connection_ready = True
                    settings_task = asyncio.create_task(
                        self._settings_sync_loop(handle, session)
                        if handle is not None
                        and executable
                        and "workspace.settings"
                        in self._app_server_coordinator.supervisor.evaluation.allowed_commands
                        else self._wait_for_shutdown()
                    )
                    await self._record_connection_state(
                        "online" if self._execution.valid else "blocked",
                        self._app_server_coordinator.local_issue
                        if self._execution.valid
                        else "inactive_host",
                    )
                    await self._event_pipeline.flush_buffer(
                        session,
                        source_instance_id=handle.instance_id if handle else None,
                    )
                    self._connection_phase = "running"
                    recovered_in = (
                        asyncio.get_running_loop().time() - self._recovery_started_at
                        if self._recovery_started_at is not None
                        else 0.0
                    )
                    self._record_lifecycle(
                        "agent.connection.recovered",
                        "ready",
                        duration_seconds=recovered_in,
                        preserved=self._execution.valid,
                    )
                    self._recovery_started_at = None
                    watched = (
                        session_task,
                        process_task,
                        client_task,
                        heartbeat_task,
                        settings_task,
                        refresh_task,
                    )
                    done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
                    if handle is None and process_task in done:
                        await process_task
                        preserve = True
                        raise ConnectionError("本机执行已恢复，重新握手发布能力。")
                    if refresh_task in done:
                        await self._stop_execution(AgentExecutionStopReason.EXECUTION_FAILED)
                        self._app_server_coordinator.clear_local_issue()
                        raise ConnectionError("主机Codex入口已更新，在空闲边界重新选择兼容档案。")
                    if self._app_server_coordinator.execution_paused and (
                        process_task in done or client_task in done
                    ):
                        done, _ = await asyncio.wait(
                            (session_task, heartbeat_task, settings_task),
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    for bg_task in (heartbeat_task, settings_task):
                        if bg_task in done:
                            await bg_task
                            raise RuntimeError("Agent连接后台任务意外结束。")
                    if session_task in done:
                        ended = await session_task
                        failure_reason = ended.reason_code or ended.reason
                        preserve = (
                            self._continuity
                            and self._execution.valid
                            and ended.kind == CodexConnectionEndKind.TRANSPORT_FAILURE
                        )
                        if not self._shutdown_event.is_set():
                            raise ended.as_exception()
                    elif process_task in done or client_task in done:
                        raise ConnectionError("Codex执行进程或JSON-RPC读取循环已停止。")
                except asyncio.CancelledError:
                    if setup_budget.expired() and not self._shutdown_event.is_set():
                        failure_reason = "attempt_timeout"
                        preserve = AgentControlConnectionPolicy.preserve_execution(
                            TimeoutError(),
                            continuity=self._continuity,
                            lease_valid=self._execution.valid,
                            process_healthy=handle is not None
                            and handle.process.returncode is None
                            and handle.client.running,
                        )
                    raise
                except (OSError, TimeoutError) as exc:
                    failure_reason = getattr(exc, "reason_code", type(exc).__name__)
                    preserve = AgentControlConnectionPolicy.preserve_execution(
                        exc,
                        continuity=self._continuity,
                        lease_valid=self._execution.valid,
                        process_healthy=handle is not None
                        and handle.process.returncode is None
                        and handle.client.running,
                    )
                    raise
                finally:
                    if self._recovery_started_at is None:
                        self._recovery_started_at = asyncio.get_running_loop().time()
                    self._record_lifecycle(
                        "agent.connection.ended",
                        "local_shutdown" if self._shutdown_event.is_set() else failure_reason,
                        duration_seconds=asyncio.get_running_loop().time() - self._connected_at,
                        preserved=preserve,
                    )
                    self._logger.info(
                        "connection_cleanup phase=%s epoch=%s preserved=%s remaining_lease=%.3f",
                        self._connection_phase,
                        self._fence.connection_epoch,
                        preserve,
                        self._execution.remaining_seconds,
                    )
                    self._connection_ready = False
                    self._fence.bind_connection(None)
                    self._active_sender = None
                    await self._queries.cancel_all()
                    try:
                        if not preserve or self._shutdown_event.is_set():
                            await self._stop_execution(
                                AgentExecutionStopReason.LOCAL_SHUTDOWN
                                if self._shutdown_event.is_set()
                                else AgentExecutionStopReason.EXECUTION_FAILED
                            )
                    finally:
                        cleanup_tasks: list[asyncio.Task[Any]] = [
                            session_task,
                            process_task,
                            client_task,
                            refresh_task,
                        ]
                        cleanup_tasks.extend(
                            task for task in (heartbeat_task, settings_task) if task is not None
                        )
                        for connection_task in cleanup_tasks:
                            connection_task.cancel()
                        await asyncio.gather(*cleanup_tasks, return_exceptions=True)
                        await self._record_connection_state(
                            "stopped" if self._shutdown_event.is_set() else "offline"
                        )

    def _set_connection_phase(self, phase: str) -> None:
        self._connection_phase = phase

    async def _synchronize_snapshot(
        self,
        handle: AppServerProcessHandle,
        session: CodexDuplexConnectionSession,
        session_task: asyncio.Task[CodexConnectionEnd],
    ) -> None:
        for attempt in range(3):
            await self._require_active_session(session_task)
            try:
                token = self._fence.capture_token()
                async with asyncio.timeout(min(10.0, self._execution.remaining_seconds)):
                    await self._send_snapshot(handle, session)
                if not self._fence.accepts_token(token):
                    raise ConnectionError("快照同步期间执行代次已变化。")
                return
            except (TimeoutError, AppServerRpcError, AppServerMessageTooLargeError) as exc:
                if attempt == 2 or not self._execution.valid or not handle.client.running:
                    raise ConnectionError("snapshot_sync_failed") from exc
                self._logger.warning(
                    "snapshot_retry attempt=%s remaining_lease=%.3f",
                    attempt + 1,
                    self._execution.remaining_seconds,
                )
                await asyncio.sleep(min(1 + attempt, self._execution.remaining_seconds))

    async def _handle_control_frame(
        self,
        frame: CodexConnectionFrame,
        sender: CodexOutboundFrameSenderPort,
    ) -> None:
        """解码并处理控制面 v2 入站帧。"""

        if sender is not self._active_sender:
            return
        if self._should_exit_for_update:
            raise ConnectionError("Agent 已停止接收新命令，准备更新。")
        decoded = self._protocol_codec.decode(frame)
        envelope = decoded.v2
        if isinstance(envelope.detail, AgentHelloAckFields):
            if self._hello_ack_event.is_set():
                raise ValueError("同一连接重复收到 hello_ack。")
            self._verify_v2_control_host(envelope.header.host_id)
            v2_ack = envelope.detail
            if isinstance(v2_ack, AgentContractHelloAckV2Detail):
                supervisor = self._app_server_coordinator.supervisor
                if supervisor.apply_server_policy(
                    v2_ack.minimum_codex_version,
                    frozenset(v2_ack.blocked_codex_versions),
                    v2_ack.digest_trusted,
                ):
                    await self._stop_execution(AgentExecutionStopReason.EXECUTION_FAILED)
                    self._app_server_coordinator.mark_policy_blocked()
                    raise ConnectionError("控制面已更新 CLI 权限，重新协商。")
                elif supervisor.policy_recovered:
                    self._app_server_coordinator.clear_local_issue()
                    raise ConnectionError("控制面已恢复 CLI 权限，重新协商。")
            if self._bounded_content:
                if (
                    not isinstance(
                        v2_ack, (AgentBoundedHelloAckV2Detail, AgentContractHelloAckV2Detail)
                    )
                    or v2_ack.content_budgets is None
                ):
                    raise ValueError("有界内容连接缺少预算确认。")
                if (
                    v2_ack.content_budgets.intersect(self._content_budgets)
                    != v2_ack.content_budgets
                ):
                    raise ValueError("服务端返回超出本地能力的预算。")
                self._content_budgets = v2_ack.content_budgets
                self._event_pipeline.update_connection_negotiation(
                    protocol_codec=self._protocol_codec,
                    content_budgets=self._content_budgets,
                )
                if isinstance(sender, CodexDuplexConnectionSession):
                    sender.restrict_message_limit(self._content_budgets.max_receive_message_bytes)
            self._fence.bind_connection(v2_ack.connection_epoch)
            self._revocation_generation = v2_ack.revocation_generation
            await self._event_pipeline.reconcile_hello_ack_cursor(
                acknowledged_event_epoch=v2_ack.acknowledged_event_epoch,
                after_seq=v2_ack.after_seq,
            )
            self._hello_ack_event.set()
            await self._confirm_first_boot(online=True)
            return
        if not self._hello_ack_event.is_set():
            raise ValueError("控制面在hello_ack之前发送了业务消息。")
        if isinstance(envelope.detail, AgentExecutionLeaseV2Detail):
            self._verify_v2_control_host(envelope.header.host_id)
            lease = envelope.detail
            if lease.enabled and self._app_server_coordinator.execution_cleanup_pending:
                return
            if not self._execution.accept(lease):
                return
            if (
                self._connection_ready
                and asyncio.get_running_loop().time() - self._connected_at
                >= self._settings.agent.heartbeat_seconds
            ):
                self._healthy_connection = True
            if not self._execution.valid:
                self._connection_ready = False
                self._app_server_coordinator.mark_execution_paused(True)
                await self._stop_execution(AgentExecutionStopReason.HOST_SWITCHED)
                await self._record_connection_state("blocked", "inactive_host")
                await sender.send(
                    self._protocol_codec.encode_v2(
                        host_id=self._settings.agent.host_id,
                        key_id=self._settings.agent.key_id,
                        message_id=uuid4(),
                        detail=AgentExecutionStoppedV2Detail(generation=lease.generation),
                    )
                )
            elif (
                self._app_server_coordinator.execution_paused
                and self._app_server_coordinator.local_issue is None
            ):
                raise ConnectionError("活动电脑已切回，重新建立本机执行进程。")
            else:
                await self._record_connection_state(
                    "online",
                    self._app_server_coordinator.local_issue,
                )
            return
        if isinstance(envelope.detail, AgentEventAckV2Detail):
            self._event_pipeline.accept_event_ack(
                envelope.detail,
                connection_epoch=self._fence.connection_epoch,
            )
            return
        if isinstance(envelope.detail, AgentReplayRequestV2Detail):
            self._verify_v2_control_host(envelope.header.host_id)
            try:
                self._command_queue.put_nowait((envelope.detail, self._fence.capture_token()))
            except asyncio.QueueFull as exc:
                raise CodexConnectionSlowConsumerError("Agent恢复处理容量已满。") from exc
            return
        if not isinstance(envelope.detail, AgentCommandV2Detail):
            raise ValueError("控制面发送了不受支持的Agent消息。")
        self._verify_v2_control_host(envelope.header.host_id)
        command = self._command_mapper.to_v1_command(
            host_id=self._settings.agent.host_id,
            command=envelope.detail,
        )
        if command.host_id != self._settings.agent.host_id:
            raise PermissionError("控制面命令host_id与本机Agent不匹配。")
        token = self._fence.capture_token()
        self._require_command_admission(command, token)
        window = command.params.get("history_window")
        if (
            command.command_type == "content.read"
            or isinstance(window, dict)
            and window.get("content_mode") == "bounded"
        ):
            reserve = (
                self._content_budgets.content_chunk_max_message_bytes
                if command.command_type == "content.read"
                else self._content_budgets.history_page_max_bytes
            )

            def failed() -> None:
                self._logger.error("bounded_query_failed")
                if isinstance(
                    self._active_sender, CodexDuplexConnectionSession
                ) and self._fence.accepts_token(token):
                    self._active_sender.request_close(code=1011, reason="query_failed")

            if not self._queries.submit(
                reserve_bytes=reserve,
                limit_bytes=self._content_budgets.query_inflight_max_bytes,
                operation=lambda: self._execute_command(command, token),
                on_failure=failed,
            ):
                # The single inbound reader handles overload replies outside the scheduler.
                self._sending_query_rejection = True
                try:
                    await self._execute_command(command, token, query_overloaded=True)
                finally:
                    self._sending_query_rejection = False
            return
        try:
            self._command_queue.put_nowait((command, token))
        except asyncio.QueueFull as exc:
            raise CodexConnectionSlowConsumerError("Agent命令处理容量已满。") from exc

    def _require_command_admission(
        self, command: CodexAgentCommand, token: AgentGenerationToken
    ) -> None:
        if not self._fence.accepts_token(token):
            raise AgentCommandAdmissionClosed("命令对应的执行代次已失效。")
        if (
            command.command_type
            not in self._app_server_coordinator.supervisor.evaluation.allowed_commands
        ):
            raise PermissionError("本机协议未授权该命令。")
        self._fence.require_command_admission(
            connection_epoch=token.connection_epoch,
            execution_generation=command.execution_generation,
            connection_ready=self._connection_ready,
            has_active_sender=self._active_sender is not None,
        )

    async def _command_loop(self) -> None:
        while not self._shutdown_event.is_set():
            queued_item, token = await self._command_queue.get()
            self._command_active = True
            try:
                if not self._fence.accepts_token(token):
                    continue
                if isinstance(queued_item, AgentReplayRequestV2Detail):
                    sender = self._active_sender
                    if sender is not None:
                        try:
                            await self._event_pipeline.replay_events(
                                queued_item,
                                sender,
                                connection_epoch=token.connection_epoch,
                                send_snapshot=lambda: self._send_snapshot(
                                    self._app_server_coordinator.handle,
                                    sender,
                                ),
                            )
                        except (ConnectionError, TimeoutError):
                            self._logger.info("回放等待下次连接同步。")
                else:
                    await self._execute_command(queued_item, token)
            finally:
                self._command_active = False
                self._command_queue.task_done()

    async def _execute_command(
        self,
        command: CodexAgentCommand,
        token: AgentGenerationToken,
        *,
        query_overloaded: bool = False,
    ) -> None:
        if not self._connection_ready or not self._fence.accepts_token(token):
            return
        window = command.params.get("history_window")
        if (
            command.command_type == "content.read"
            or isinstance(window, dict)
            and window.get("content_mode") == "bounded"
        ):
            if not self._bounded_content or not isinstance(
                self._active_sender, CodexDuplexConnectionSession
            ):
                raise ValueError("当前连接未协商正文读取。")
            handle = self._app_server_coordinator.handle
            self._require_command_admission(command, token)
            if handle.profile is None:
                raise ValueError("未通过协议校验，无法读取正文。")
            await AgentContentQueryHandler(
                host_id=self._settings.agent.host_id,
                key_id=self._settings.agent.key_id,
                client=handle.client,
                cache=self._history_window_cache,
                budgets=self._content_budgets,
                timeline_store=self._event_pipeline.timeline_store,
                sanitize=self._sanitize_thread_read_product_result,
                sanitize_source=self._sanitize_history_source_item,
                validate_workspace=self._workspace_registry.resolve_root,
                source_epoch=self._event_pipeline.event_epoch,
                source_seq=self._event_pipeline.last_event_seq,
                app_server_instance_id=handle.instance_id,
            ).execute(command, self._active_sender, overloaded=query_overloaded)
            return
        handle = self._app_server_coordinator.handle
        executor = AgentCommandExecutor(
            journal=self._journal,
            client=handle.client,
            command_policy=AgentCommandPolicy(
                self._workspace_registry,
                self._resolve_command_security_policy(command),
            ),
            admission_check=lambda: self._require_command_admission(command, token),
            ack_sender=lambda ack: self._send_current_ack(ack, token),
            result_sender=lambda result: self._send_current_result(result, command, handle, token),
            approval_reply_handler=self._reply_approval,
            history_capacity_registry=self._history_capacity_registry,
            history_window_cache=self._history_window_cache,
            timeline_store=self._event_pipeline.timeline_store,
            worktree_port=self._worktree_port,
            execution_root_store=self._execution_root_store,
            workspace_registry=self._workspace_registry,
            workspace_settings_handler=self._apply_project_settings,
            execution_settings_resolver=self._resolve_project_parameters,
        )
        self._execution_resolved = None
        await executor.execute(command)
        if command.command_type in {"thread.start", "thread.resume"} or (
            command.command_type == "turn.start"
            and self._execution_resolved is not None
            and self._execution_resolved.applied_state != "applied"
        ):
            sender = self._active_sender
            if (
                sender is not None
                and self._connection_ready
                and self._execution.valid
                and self._fence.accepts_token(token)
            ):
                try:
                    await self._send_snapshot(self._app_server_coordinator.handle, sender)
                except (ConnectionError, TimeoutError):
                    self._logger.info("命令已收束，快照等待下次连接同步。")

    async def _send_current_ack(
        self, ack: CodexAgentCommandAck, token: AgentGenerationToken
    ) -> None:
        if not self._fence.accepts_token(token):
            return
        sender = self._active_sender
        if sender is not None and self._connection_ready:
            try:
                await self._send_command_ack(sender, ack)
            except (ConnectionError, TimeoutError):
                self._logger.info("命令ACK暂未送达，保留原账本。")

    async def _send_current_result(
        self,
        result: CodexAgentCommandResult,
        command: CodexAgentCommand,
        handle: AppServerProcessHandle,
        token: AgentGenerationToken,
    ) -> None:
        if not self._fence.accepts_token(token):
            return
        if command.command_type == "turn.start" and isinstance(result.result, dict):
            turn = result.result.get("turn")
            if isinstance(turn, dict):
                turn_id = turn.get("id")
                if isinstance(turn_id, str) and turn_id not in self._completed_turns:
                    raw_status = turn.get("status")
                    status = raw_status if isinstance(raw_status, str) else None
                    if not is_app_server_turn_terminal(status):
                        self._running_turns.add(turn_id)
                        if status != "inProgress":
                            thread_id = command.params.get("threadId")
                            self._schedule_unknown_turn_reconciliation(
                                thread_id=thread_id if isinstance(thread_id, str) else None,
                                turn_id=turn_id,
                                source_instance_id=handle.instance_id,
                                completed_notification=False,
                            )
        sender = self._active_sender if self._connection_ready else None
        try:
            await self._send_command_result(
                sender,
                result,
                command_type=command.command_type,
                command=command,
                source_instance_id=handle.instance_id,
            )
        except (ConnectionError, TimeoutError):
            self._logger.info("命令结果暂未送达，按原命令ID核对。")

    async def _apply_project_settings(self, command: CodexAgentCommand) -> JsonValue:
        key = command.params.get("workspace_key")
        if not isinstance(key, str):
            raise ValueError("项目身份无效。")
        self._workspace_registry.resolve_root(key)
        request = ProjectExecutionSettingsApply.model_validate(command.params.get("settings"))
        handle = self._app_server_coordinator.handle
        token = self._fence.capture_token()
        effective = await self._project_execution.apply(key, request, handle.client)
        if self._active_sender is not None and self._fence.accepts_token(token):
            await self._send_snapshot(handle, self._active_sender)
        return effective.model_dump(mode="json")

    async def _resolve_project_parameters(
        self,
        key: str,
        method: str,
        cwd: str,
    ) -> dict[str, JsonValue]:
        effective = await self._project_execution.resolve(
            key,
            self._app_server_coordinator.handle.client,
        )
        self._execution_resolved = effective
        return self._project_execution.build_parameters(method, effective, cwd)

    def _resolve_command_security_policy(
        self,
        command: CodexAgentCommand,
    ) -> AgentAppServerSecurityPolicy:
        local_policy = self._settings.app_server_security.to_policy()
        if command.command_type not in {"thread.start", "thread.resume", "turn.start"}:
            return local_policy
        if command.sandbox_mode is None or command.approval_policy is None:
            raise PermissionError("Agent命令缺少用户确认的执行限制。")
        return AgentAppServerSecurityPolicy(
            approval_policy=command.approval_policy.value,
            approvals_reviewer=local_policy.approvals_reviewer,
            sandbox_mode=command.sandbox_mode.value,
        )

    async def _send_snapshot(
        self,
        handle: AppServerProcessHandle,
        sender: CodexOutboundFrameSenderPort,
    ) -> None:
        token = self._fence.capture_token()
        if sender is not self._active_sender or handle.instance_id != token.app_server_instance_id:
            return
        execution_generation = token.lease_generation
        builder = AgentSnapshotBuilder(
            execution_root_store=self._execution_root_store,
            host_id=self._settings.agent.host_id,
            workspace_registry=self._workspace_registry,
            client=handle.client,
            app_server_instance_id=handle.instance_id,
            journal=self._journal,
            history_capacity_registry=self._history_capacity_registry,
        )
        snapshot = await builder.build()
        if not self._fence.accepts_token(token):
            return
        workspaces = []
        for workspace in snapshot.workspaces:
            if not self._fence.accepts_token(token):
                return
            try:
                if (
                    "workspace.settings"
                    not in self._app_server_coordinator.supervisor.evaluation.allowed_commands
                ):
                    raise ValueError("当前仅可读取上游会话。")
                effective = await self._project_execution.resolve(workspace.key, handle.client)
            except (OSError, ValueError, RuntimeError) as exc:
                local = await asyncio.to_thread(
                    self._project_execution.read_workspace,
                    workspace.key,
                )
                effective = CodexWorkspaceExecutionPreferences(
                    requested=local.execution_overrides,
                    local_revision=local.execution_revision,
                    applied_state="blocked",
                    error=str(exc)[:512],
                )
            workspaces.append(workspace.model_copy(update={"execution_preferences": effective}))
        snapshot = snapshot.model_copy(update={"workspaces": workspaces})
        page_index = 0
        while True:
            v2_snapshot = await builder.build_v2(
                page_index=page_index,
                page_size=self._settings.agent.snapshot_page_size,
                max_page_bytes=self._settings.agent.max_control_message_bytes,
                encoded_size=lambda value: len(
                    self._protocol_codec.encode_v2(
                        host_id=self._settings.agent.host_id,
                        key_id=self._settings.agent.key_id,
                        message_id=UUID(int=0),
                        detail=value.model_copy(
                            update={"execution_generation": execution_generation}
                        ),
                    )
                    .model_dump_json()
                    .encode("utf-8")
                ),
                pending_approvals=self._approval_tracker.build_pending_snapshots(),
                snapshot=snapshot,
            )
            if not self._execution.valid or not self._fence.accepts_token(token):
                return
            v2_snapshot = v2_snapshot.model_copy(
                update={"execution_generation": execution_generation}
            )
            await sender.send(
                self._protocol_codec.encode_v2(
                    host_id=self._settings.agent.host_id,
                    key_id=self._settings.agent.key_id,
                    message_id=uuid4(),
                    detail=v2_snapshot,
                )
            )
            if v2_snapshot.continuation_token is None:
                break
            page_index += 1

    async def _settings_sync_loop(
        self,
        handle: AppServerProcessHandle,
        sender: CodexOutboundFrameSenderPort,
    ) -> None:
        previous: tuple[str, ...] | None = None
        while True:
            await asyncio.sleep(15)
            if not self._execution.enabled or self._app_server_coordinator.execution_paused:
                continue
            try:
                values = []
                for workspace in self._workspace_registry.list_workspaces():
                    effective = await self._project_execution.resolve(
                        workspace.key,
                        handle.client,
                    )
                    values.append(effective.model_dump_json())
                signature = tuple(values)
                if signature != previous:
                    await self._send_snapshot(handle, sender)
                    previous = signature
            except (OSError, RuntimeError, ValueError, AppServerRpcError):
                try:
                    await self._send_snapshot(handle, sender)
                except (OSError, RuntimeError, ValueError, AppServerRpcError):
                    self._logger.warning("本机项目设置暂时无法同步，将在下次检查重试。")

    def _read_runtime_status(self) -> AgentRuntimeStatus | None:
        """读取本连接代次 hello 的最新运行态快照（绝不包含任何 stderr 原文）。"""

        status = self._runtime_status_reader() if self._runtime_status_reader else None
        local_issue = self._app_server_coordinator.local_issue
        if local_issue:
            return (status or AgentRuntimeStatus()).model_copy(
                update={
                    "doctor_state": AgentDoctorCheckState.BLOCKED,
                    "doctor_checked_at": datetime.now(UTC),
                    "doctor_issue_codes": (local_issue,),
                }
            )
        return status

    def _resolve_active_event_instance_id(self) -> str | None:
        return current_app_server_event_instance_id()

    async def _accept_app_server_notification(self, method: str, params: JsonValue) -> None:
        source_instance_id = self._resolve_active_event_instance_id()
        if source_instance_id is None or not self._fence.accepts_app_server_event(
            source_instance_id
        ):
            return
        if method in {
            "item/agentMessage/delta",
            "item/commandExecution/outputDelta",
            "item/fileChange/outputDelta",
        } and isinstance(params, dict):
            delta = params.get("delta")
            if isinstance(delta, str) and len(delta) > 65536:
                for offset in range(0, len(delta), 65536):
                    await self._accept_app_server_notification(
                        method,
                        {**params, "delta": delta[offset : offset + 65536]},
                    )
                return
        if isinstance(params, dict) and method in {"turn/started", "turn/completed"}:
            turn = params.get("turn")
            raw_thread_id = params.get("threadId")
            thread_id_value = raw_thread_id if isinstance(raw_thread_id, str) else None
            if isinstance(turn, dict):
                raw_turn_id = turn.get("id")
                if isinstance(raw_turn_id, str):
                    turn_id_value = raw_turn_id
                    raw_status = turn.get("status")
                    turn_status = raw_status if isinstance(raw_status, str) else None
                    if turn_status == "inProgress":
                        if turn_id_value not in self._completed_turns:
                            self._running_turns.add(turn_id_value)
                    elif is_app_server_turn_terminal(turn_status):
                        self._running_turns.discard(turn_id_value)
                        self._completed_turns.append(turn_id_value)
                        if thread_id_value:
                            await self._approval_tracker.handle_turn_terminal(
                                thread_id=thread_id_value,
                                turn_id=turn_id_value,
                                source_instance_id=source_instance_id,
                            )
                    elif turn_id_value not in self._completed_turns:
                        self._running_turns.add(turn_id_value)
                        await self._event_pipeline.record_protocol_warning(
                            AppServerProtocolWarning(
                                "App Server上报了未知回合状态，将触发权威线程状态核对收口。",
                                reason_code="unknown_turn_status",
                                method=method,
                            ),
                            handle=self._app_server_coordinator.current_handle,
                            source_instance_id=source_instance_id,
                        )
                        self._schedule_unknown_turn_reconciliation(
                            thread_id=thread_id_value,
                            turn_id=turn_id_value,
                            source_instance_id=source_instance_id,
                            completed_notification=(method == "turn/completed"),
                        )
        if not self._fence.accepts_app_server_event(source_instance_id):
            return
        if method == AppServerNotificationName.SERVER_REQUEST_RESOLVED.value:
            await self._approval_tracker.handle_server_request_resolved(
                params,
                method=method,
                source_instance_id=source_instance_id,
            )
            return
        adapter = self._app_server_coordinator.protocol_adapter
        original_item_detail: AppServerProductNotificationDetail | None = None
        if (
            self._bounded_content
            and method in {"item/started", "item/completed"}
            and isinstance(params, dict)
        ):
            raw_item, thread_id = params.get("item"), params.get("threadId")
            if isinstance(raw_item, dict) and isinstance(thread_id, str):
                binding = self._execution_root_store.load(thread_id)
                if binding is not None:
                    original = adapter.adapt_notification(
                        method=method,
                        params={
                            **params,
                            "item": self._sanitize_history_source_item(thread_id, raw_item),
                        },
                    ).notification
                    if original is not None:
                        original_item_detail = self._sanitize_file_change_detail(original.detail)
                    item = AgentContentReader(self._history_window_cache).describe_item(
                        self._sanitize_history_source_item(thread_id, raw_item),
                        workspace_key=binding.workspace_key,
                        thread_id=thread_id,
                        expected_generation=self._history_window_cache.invalidation_generation,
                    )
                    descriptor = item.get("contentDescriptor")
                    if isinstance(descriptor, dict):
                        descriptor = {
                            key: value
                            for key, value in descriptor.items()
                            if key not in {"content_ref", "expires_at"}
                        }
                        descriptor.update(
                            availability="unavailable",
                            unavailable_reason="content_reference_expired",
                        )
                        item = {**item, "contentDescriptor": descriptor}
                    params = {**params, "item": item}
        adapted = adapter.adapt_notification(method=method, params=params)
        notification = adapted.notification
        if notification is None:
            await self._event_pipeline.record_protocol_warning(
                AppServerProtocolWarning(
                    "App Server通知未通过已审核产品适配。",
                    reason_code=(
                        adapted.warning_reason.value
                        if adapted.warning_reason is not None
                        else "malformed_payload"
                    ),
                    method=adapted.warning_method or method,
                ),
                handle=self._app_server_coordinator.current_handle,
                source_instance_id=source_instance_id,
            )
            return
        sanitized_detail = self._sanitize_file_change_detail(notification.detail)
        if sanitized_detail is not notification.detail:
            notification = notification.model_copy(update={"detail": sanitized_detail})
        self._invalidate_history_window_for_notification(sanitized_detail)
        product_detail = sanitized_detail
        if (
            isinstance(product_detail, AppServerItemChangedDetail)
            and isinstance(product_detail.item, AppServerDiffItem)
            and product_detail.turn_id is not None
        ):
            await self._approval_tracker.record_file_change_item(
                product_detail,
                source_instance_id=source_instance_id,
            )
        mapped_detail = self._event_pipeline.map_product_notification(
            notification.detail,
            method,
        )
        stored_detail = original_item_detail or product_detail
        if (
            isinstance(product_detail, AppServerItemChangedDetail)
            and product_detail.item.content is not None
            and isinstance(stored_detail, AppServerItemChangedDetail)
        ):
            content_descriptor = product_detail.item.content
            field = {
                "command": "output",
                "diff": "unified_diff",
                "plan": "explanation",
            }.get(stored_detail.item.kind, "text")
            body = getattr(stored_detail.item, field, "")
            if hashlib.sha256(body.encode("utf-8")).hexdigest() != content_descriptor.revision:
                stored_detail = product_detail
        self._event_pipeline.capture_timeline(
            stored_detail,
            source_instance_id=source_instance_id,
        )
        await self._event_pipeline.queue_v2_event(
            mapped_detail,
            source_instance_id=source_instance_id,
        )
        if isinstance(mapped_detail, AppServerTurnChangedDetail) or (
            mapped_detail.kind == "turn_changed"
            and getattr(mapped_detail, "method", None) is AppServerNotificationName.TURN_COMPLETED
        ):
            thread_for_refresh = getattr(mapped_detail, "thread_id", None)
            if isinstance(thread_for_refresh, str) and thread_for_refresh:
                self._schedule_metadata_refresh(
                    thread_for_refresh,
                    source_instance_id=source_instance_id,
                )

    def _schedule_unknown_turn_reconciliation(
        self,
        *,
        thread_id: str | None,
        turn_id: str,
        source_instance_id: str,
        completed_notification: bool,
    ) -> None:
        if not self._fence.accepts_app_server_event(source_instance_id):
            return
        if not thread_id:
            return
        task_key = f"{thread_id}:{turn_id}"
        existing = self._turn_reconcile_tasks.get(task_key)
        if existing is not None and not existing.done():
            if not completed_notification:
                return
            # 收到完成通知后，旧的 started 核对不能再阻止本轮收口。
            existing.cancel()
        task = asyncio.create_task(
            self._reconcile_unknown_turn_status(
                thread_id=thread_id,
                turn_id=turn_id,
                source_instance_id=source_instance_id,
            )
        )
        self._turn_reconcile_tasks[task_key] = task

    async def _reconcile_unknown_turn_status(
        self,
        *,
        thread_id: str,
        turn_id: str,
        source_instance_id: str,
    ) -> None:
        """对未知非 inProgress 回合状态向 App Server 核对，确认已结束时统一释放运行态。"""

        task_key = f"{thread_id}:{turn_id}"
        try:
            if not self._fence.accepts_app_server_event(source_instance_id):
                return
            handle = self._app_server_coordinator.current_handle
            if handle is None or handle.profile is None:
                return
            self._schedule_metadata_refresh(thread_id, source_instance_id=source_instance_id)
            # 不拉取整条历史。未知值、缺页和暂时的 RPC 故障均不能证明终态。
            while self._fence.accepts_app_server_event(source_instance_id):
                if turn_id not in self._running_turns:
                    return
                try:
                    page = await handle.client.request(
                        "thread/turns/list",
                        {
                            "threadId": thread_id,
                            "itemsView": "notLoaded",
                            "sortDirection": "desc",
                            "limit": 32,
                        },
                        timeout_seconds=AGENT_METADATA_REFRESH_TIMEOUT_SECONDS,
                    )
                except (ConnectionError, RuntimeError, TimeoutError, ValueError):
                    page = None
                if not self._fence.accepts_app_server_event(source_instance_id):
                    return
                if turn_id not in self._running_turns:
                    return
                turns = page.get("data") if isinstance(page, dict) else None
                status = (
                    next(
                        (
                            turn.get("status")
                            for turn in turns
                            if isinstance(turn, dict) and turn.get("id") == turn_id
                        ),
                        None,
                    )
                    if isinstance(turns, list)
                    else None
                )
                if status == "inProgress":
                    return
                if not isinstance(status, str) or not is_app_server_turn_terminal(status):
                    await asyncio.sleep(30)
                    continue
                self._running_turns.discard(turn_id)
                self._completed_turns.append(turn_id)
                await self._approval_tracker.handle_turn_terminal(
                    thread_id=thread_id,
                    turn_id=turn_id,
                    source_instance_id=source_instance_id,
                )
                resolved = AppServerTurnChangedDetail(
                    thread_id=thread_id,
                    turn_id=turn_id,
                    status=status,
                )
                self._event_pipeline.capture_timeline(
                    resolved, source_instance_id=source_instance_id
                )
                await self._event_pipeline.queue_v2_event(
                    self._event_pipeline.map_product_notification(resolved, "turn/completed"),
                    source_instance_id=source_instance_id,
                )
                return
        except asyncio.CancelledError:
            raise
        finally:
            current = self._turn_reconcile_tasks.get(task_key)
            if current is asyncio.current_task():
                self._turn_reconcile_tasks.pop(task_key, None)

    def _invalidate_history_window_for_notification(
        self,
        detail: AppServerProductNotificationDetail,
    ) -> None:
        if isinstance(detail, AppServerThreadChangedDetail):
            thread_id = detail.thread.thread_id
        elif isinstance(
            detail,
            (
                AppServerThreadMetadataChangedDetail,
                AppServerTurnChangedDetail,
                AppServerItemChangedDetail,
                AppServerItemDeltaDetail,
                AppServerPlanChangedDetail,
                AppServerDiffChangedDetail,
            ),
        ):
            thread_id = detail.thread_id
        else:
            return
        self._history_window_cache.invalidate_thread(thread_id)

    def _sanitize_file_change_detail(
        self,
        detail: AppServerProductNotificationDetail,
    ) -> AppServerProductNotificationDetail:
        if isinstance(detail, AppServerItemChangedDetail) and isinstance(
            detail.item, AppServerDiffItem
        ):
            return detail.model_copy(
                update={
                    "item": self._sanitize_file_change_item(
                        thread_id=detail.thread_id,
                        item=detail.item,
                    )
                }
            )
        if isinstance(detail, AppServerDiffChangedDetail):
            return detail.model_copy(
                update={"unified_diff": self._remove_diff_path_metadata(detail.unified_diff)}
            )
        return detail

    def _sanitize_history_source_item(
        self,
        thread_id: str,
        item: dict[str, JsonValue],
    ) -> dict[str, JsonValue]:
        if item.get("type") != "fileChange":
            return item
        root = self._read_trusted_execution_root(thread_id)
        changes = item.get("changes")
        if root is None or not isinstance(changes, list):
            return {**item, "changes": []}
        retained: list[JsonValue] = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            raw_path = change.get("path")
            if not isinstance(raw_path, str):
                continue
            path = self._to_trusted_relative_path(raw_path, root)
            kind = change.get("kind")
            if path is None or not isinstance(kind, dict):
                continue
            move = kind.get("move_path")
            if isinstance(move, str):
                move = self._to_trusted_relative_path(move, root)
                if move is None:
                    continue
            retained.append(
                {
                    **change,
                    "path": path,
                    "kind": {**kind, "move_path": move},
                    "diff": self._remove_diff_path_metadata(str(change.get("diff") or "")),
                }
            )
        return {**item, "changes": retained}

    def _sanitize_thread_read_product_result(
        self,
        result: AppServerThreadReadProductResult,
    ) -> AppServerThreadReadProductResult:
        sanitized_turns = tuple(
            turn.model_copy(
                update={
                    "items": tuple(
                        self._sanitize_file_change_item(result.thread.thread_id, item)
                        if isinstance(item, AppServerDiffItem)
                        else item
                        for item in turn.items
                    )
                }
            )
            for turn in result.turns
        )
        return result.model_copy(update={"turns": sanitized_turns})

    def _sanitize_file_change_item(
        self,
        thread_id: str,
        item: AppServerDiffItem,
    ) -> AppServerDiffItem:
        root = self._read_trusted_execution_root(thread_id)
        if root is None:
            return item.model_copy(update={"unified_diff": "", "changes": ()})
        changes: list[AppServerFileChange] = []
        for change in item.changes:
            path = self._to_trusted_relative_path(change.path, root)
            if path is None:
                continue
            old_path = (
                self._to_trusted_relative_path(change.old_path, root)
                if change.old_path is not None
                else None
            )
            if change.old_path is not None and old_path is None:
                continue
            changes.append(
                change.model_copy(
                    update={
                        "path": path,
                        "old_path": old_path,
                        "diff": self._remove_diff_path_metadata(change.diff),
                    }
                )
            )
        return item.model_copy(update={"unified_diff": "", "changes": tuple(changes)})

    def _read_trusted_execution_root(self, thread_id: str) -> Path | None:
        binding = self._execution_root_store.load(thread_id)
        if binding is None:
            return None
        try:
            workspace_root = self._workspace_registry.resolve_root(binding.workspace_key)
            execution_root = binding.execution_root.resolve(strict=True)
        except (OSError, ValueError):
            return None
        if execution_root != workspace_root and not execution_root.is_relative_to(workspace_root):
            return None
        return execution_root

    @staticmethod
    def _to_trusted_relative_path(value: str, root: Path) -> str | None:
        try:
            candidate = Path(value)
            resolved = (
                candidate.resolve(strict=False)
                if candidate.is_absolute()
                else (root / candidate).resolve(strict=False)
            )
            if resolved == root or not resolved.is_relative_to(root):
                return None
            return str(resolved.relative_to(root))[:1_024]
        except (OSError, ValueError):
            return None

    @staticmethod
    def _remove_diff_path_metadata(value: str) -> str:
        path_metadata_prefixes = (
            "diff --git ",
            "index ",
            "--- ",
            "+++ ",
            "rename from ",
            "rename to ",
            "similarity index ",
            "new file mode ",
            "deleted file mode ",
        )
        return "\n".join(
            line for line in value.splitlines() if not line.startswith(path_metadata_prefixes)
        )

    def _schedule_metadata_refresh(
        self,
        thread_id: str,
        *,
        source_instance_id: str,
    ) -> None:
        if not self._fence.accepts_app_server_event(source_instance_id):
            return
        existing = self._metadata_refresh_tasks.get(thread_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._refresh_thread_metadata(
                thread_id,
                source_instance_id=source_instance_id,
            )
        )
        self._metadata_refresh_tasks[thread_id] = task

    async def _refresh_thread_metadata(
        self,
        thread_id: str,
        *,
        source_instance_id: str,
    ) -> None:
        try:
            await asyncio.sleep(AGENT_METADATA_REFRESH_DEBOUNCE_SECONDS)
            if not self._fence.accepts_app_server_event(source_instance_id):
                return
            handle = self._app_server_coordinator.current_handle
            if handle is None or handle.profile is None or handle.instance_id != source_instance_id:
                return
            result = await handle.client.request(
                "thread/read",
                {"threadId": thread_id, "includeTurns": False},
                timeout_seconds=AGENT_METADATA_REFRESH_TIMEOUT_SECONDS,
            )
            if not self._fence.accepts_app_server_event(source_instance_id):
                return
            snapshot = self._app_server_coordinator.protocol_adapter.adapt_thread_read_result(
                result
            )
            await self._event_pipeline.queue_v2_event(
                AgentThreadChangedEventDetail(
                    method=AppServerNotificationName.THREAD_STATUS_CHANGED,
                    thread=snapshot.thread,
                ),
                source_instance_id=source_instance_id,
            )
        except asyncio.CancelledError:
            raise
        except (ConnectionError, RuntimeError, TimeoutError, ValueError, AppServerRpcError):
            self._logger.warning(
                "Agent会话权威元数据刷新失败：thread_id=%s",
                thread_id,
            )
        finally:
            current = self._metadata_refresh_tasks.get(thread_id)
            if current is asyncio.current_task():
                self._metadata_refresh_tasks.pop(thread_id, None)

    async def _accept_app_server_request(
        self,
        request_id: JsonRpcId,
        method: str,
        params: JsonValue,
    ) -> None:
        source_instance_id = self._resolve_active_event_instance_id()
        handle = self._app_server_coordinator.current_handle
        if (
            source_instance_id is None
            or handle is None
            or handle.instance_id != source_instance_id
            or not self._fence.accepts_app_server_event(source_instance_id)
        ):
            return
        if (
            "approval.decision"
            not in self._app_server_coordinator.supervisor.evaluation.allowed_commands
        ):
            await handle.client.reply_error(request_id, code=-32601, message="Approval unavailable")
            return
        await self._approval_tracker.accept_server_request(
            request_id,
            method,
            params,
            client=handle.client,
            source_instance_id=source_instance_id,
        )

    async def _reply_approval(self, command: CodexAgentCommand) -> JsonValue:
        handle = self._app_server_coordinator.handle
        return await self._approval_tracker.reply_approval(
            command,
            client=handle.client,
            current_instance_id=handle.instance_id,
        )

    def _build_approval_display(
        self,
        *,
        mapping: Mapping[str, JsonValue],
        approval_kind: str,
        risk_level: Literal["normal", "high"],
        reason: JsonValue | None,
    ) -> AgentApprovalDisplaySummary:
        if hasattr(self, "_approval_tracker"):
            return self._approval_tracker.build_approval_display(
                mapping=mapping,
                approval_kind=approval_kind,
                risk_level=risk_level,
                reason=reason,
            )
        fallback = AgentApprovalTracker(
            fence=AgentGenerationFence(),
            event_emitter=self._noop_approval_event,
            warning_emitter=self._noop_approval_warning,
        )
        return fallback.build_approval_display(
            mapping=mapping,
            approval_kind=approval_kind,
            risk_level=risk_level,
            reason=reason,
        )

    @staticmethod
    def _allowed_approval_actions(
        *,
        approval_kind: str,
        mapping: Mapping[str, JsonValue],
        file_review_available: bool = True,
    ) -> tuple[CodexApprovalDecision, ...]:
        return AgentApprovalTracker.allowed_approval_actions(
            approval_kind=approval_kind,
            mapping=mapping,
            file_review_available=file_review_available,
        )

    @staticmethod
    async def _noop_approval_event(_detail: Any, _instance_id: str) -> None:
        return None

    @staticmethod
    async def _noop_approval_warning(
        _warning: AppServerProtocolWarning,
        _instance_id: str,
    ) -> None:
        return None

    async def _accept_protocol_warning(self, warning: AppServerProtocolWarning | str) -> None:
        source_instance_id = self._resolve_active_event_instance_id()
        await self._event_pipeline.record_protocol_warning(
            warning,
            handle=self._app_server_coordinator.current_handle,
            source_instance_id=source_instance_id,
        )

    async def _send_command_ack(
        self,
        sender: CodexOutboundFrameSenderPort,
        ack: CodexAgentCommandAck,
    ) -> None:
        state = "executing" if ack.state == "accepted" else ack.state
        if state not in {"received", "executing", "completed", "failed", "unknown"}:
            state = "unknown"
        await sender.send(
            self._protocol_codec.encode_v2(
                host_id=self._settings.agent.host_id,
                key_id=self._settings.agent.key_id,
                message_id=uuid4(),
                detail=AgentCommandAckV2Detail(
                    command_id=ack.command_id,
                    operation_id=ack.operation_id,
                    state=cast(
                        Literal["received", "executing", "completed", "failed", "unknown"],
                        state,
                    ),
                    replayed=ack.replayed,
                    recovery_required=ack.recovery_required,
                ),
            )
        )

    async def _send_command_result(
        self,
        sender: CodexOutboundFrameSenderPort | None,
        result: CodexAgentCommandResult,
        *,
        command_type: str | None = None,
        command: CodexAgentCommand | None = None,
        source_instance_id: str,
    ) -> None:
        if (
            result.outcome == "completed"
            and self._execution_resolved is not None
            and command is not None
        ):
            key = command.params.get("workspace_key")
            if isinstance(key, str) and command.command_type in {
                "thread.start",
                "thread.resume",
                "turn.start",
            }:
                self._project_execution.confirm(key, self._execution_resolved)
        thread_id, turn_id = read_upstream_identifiers(result.result)
        if thread_id is None and command is not None:
            requested_thread_id = command.params.get("threadId")
            if isinstance(requested_thread_id, str):
                thread_id = requested_thread_id
        if (
            command_type == "turn.start"
            and result.outcome == "completed"
            and thread_id
            and turn_id
            and self._execution_resolved is not None
        ):
            effective = self._execution_resolved
            access = {
                "danger-full-access": "完全访问",
                "workspace-write": "工作区写入",
                "read-only": "只读",
            }[effective.sandbox_mode.value]
            approval = {
                "never": "不请求普通命令审批",
                "untrusted": "不受信任的命令需要审批",
                "on-request": "按需审批",
            }.get(effective.approval_policy.value, effective.approval_policy.value)
            item = AppServerNoticeItem(
                item_id=f"execution-settings-{turn_id}",
                label="本轮执行设置",
                text=(
                    f"{effective.model or '本机默认模型'} · "
                    f"{effective.reasoning_effort or '默认推理强度'} · "
                    f"{access} · {approval}"
                ),
            )
            await self._event_pipeline.capture_turn_execution_notice(
                thread_id=thread_id,
                turn_id=turn_id,
                item=item,
                source_instance_id=source_instance_id,
            )
        typed_result: AgentCommandResultPayload | None = None
        if (
            command_type == "thread.read"
            and result.outcome == "completed"
            and result.result is not None
        ):
            product_result = self._sanitize_thread_read_product_result(
                self._app_server_coordinator.protocol_adapter.adapt_thread_read_result(
                    result.result
                )
            )
            product_result = self._event_pipeline.supplement_thread_read_result(
                product_result,
                sanitize_result=self._sanitize_thread_read_product_result,
            )
            typed_result = AgentThreadReadCommandResult(snapshot=product_result)
        if sender is None:
            return
        frame = self._protocol_codec.encode_v2(
            host_id=self._settings.agent.host_id,
            key_id=self._settings.agent.key_id,
            message_id=uuid4(),
            detail=AgentCommandResultV2Detail(
                command_id=result.command_id,
                operation_id=result.operation_id,
                outcome=result.outcome,
                result=typed_result,
                reference=AgentCommandResultReference(
                    upstream_thread_id=thread_id,
                    upstream_turn_id=turn_id,
                    status=result.outcome,
                ),
                error_code=result.error_code,
                error_summary=result.error_message,
            ),
        )
        if (
            len(frame.model_dump_json().encode("utf-8"))
            > self._settings.agent.max_control_message_bytes
        ):
            detail = AgentCommandResultV2Detail(
                command_id=result.command_id,
                operation_id=result.operation_id,
                outcome="failed" if command_type in {"thread.read", "thread.list"} else "unknown",
                error_code="message_too_large",
                error_summary="命令结果超过网络消息容量。",
            )
            frame = self._protocol_codec.encode_v2(
                host_id=self._settings.agent.host_id,
                key_id=self._settings.agent.key_id,
                message_id=uuid4(),
                detail=detail,
            )
        await sender.send(frame)

    def _verify_v2_control_host(self, host_id: UUID) -> None:
        if host_id != self._settings.agent.host_id:
            raise PermissionError("控制面v2消息host_id与本机Agent不匹配。")
