"""Agent WSS 产品协议 v2 会话入口。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Final, cast
from uuid import UUID, uuid4

from pydantic import JsonValue

from src.application.ports.codex_agent_revocation_signal_port import (
    CodexAgentRevocationSignalPort,
)
from src.core.codex_contract.agent_content_contract import AgentContentBudgets
from src.core.codex_contract.agent_device_auth_contract import AgentDevicePrincipal
from src.core.codex_contract.agent_protocol_contract import (
    AgentConversationSnapshotDetail,
    CodexAgentApprovalOpened,
    CodexAgentCommandAck,
    CodexAgentCommandResult,
    CodexAgentHeartbeat,
    CodexAgentHello,
    CodexAgentRealtimeEvent,
    CodexAgentStateSnapshot,
    CodexAgentWorkspaceSnapshot,
)
from src.core.codex_contract.agent_protocol_v2_contract import (
    AgentApprovalOpenedEventDetail,
    AgentBoundedHelloAckV2Detail,
    AgentBoundedHelloV2Detail,
    AgentCommandAckV2Detail,
    AgentCommandResultPayload,
    AgentCommandResultReference,
    AgentCommandResultV2Detail,
    AgentCommandV2Detail,
    AgentContentReadCommandResult,
    AgentContractHelloAckV2Detail,
    AgentContractHelloV2Detail,
    AgentDiffChangedEventDetail,
    AgentEventAckV2Detail,
    AgentEventBatchV2Detail,
    AgentEventDetail,
    AgentEventRecord,
    AgentExecutionLeaseV2Detail,
    AgentExecutionStoppedV2Detail,
    AgentGapEventDetail,
    AgentHeartbeatV2Detail,
    AgentHelloAckV2Detail,
    AgentHelloFields,
    AgentItemChangedEventDetail,
    AgentItemDeltaEventDetail,
    AgentPlanChangedEventDetail,
    AgentProtocolV2Detail,
    AgentStateSnapshotV2Detail,
    AgentThreadChangedEventDetail,
    AgentThreadMetadataChangedEventDetail,
    AgentThreadReadCommandResult,
    AgentTurnChangedEventDetail,
)
from src.core.codex_contract.app_server_product_contract import (
    AppServerAgentMessageItem,
    AppServerCommandItem,
    AppServerContextCompactionItem,
    AppServerDiffItem,
    AppServerPlanItem,
    AppServerProductTimelineItem,
    AppServerUserMessageItem,
)
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerNotificationName,
)
from src.core.codex_contract.app_server_used_contract import (
    AppServerContractEvaluation,
    CodexCommandAuthorization,
    CodexCompatibilityState,
)
from src.core.codex_contract.approval_contract import CodexApprovalKind
from src.core.codex_contract.codex_runtime_contract import CodexRuntimeSettings
from src.core.codex_contract.connection_session_contract import (
    CodexConnectionFrame,
    CodexConnectionPresenceExpiredError,
    CodexConnectionProtocolVersion,
    CodexConnectionSlowConsumerError,
    CodexHostOfflineError,
    CodexOutboundFrameSenderPort,
)
from src.core.codex_contract.presence_contract import (
    CodexHostPresence,
    CodexHostPresenceOwner,
)
from src.core.codex_contract.product_command_contract import CodexProductCommandCatalog
from src.domain.codex.codex_compatibility_policy import (
    CodexCompatibilityDecision,
    CodexCompatibilityPolicy,
    CodexConnectionCompatibilityTuple,
)
from src.infrastructure.codex.agent_protocol_codec import (
    AgentCommandV2Mapper,
    AgentProtocolCodecRegistry,
    DecodedAgentProtocolMessage,
)
from src.infrastructure.codex.codex_active_host_service import CodexActiveHostService
from src.infrastructure.codex.codex_agent_event_cursor_store import (
    CodexAgentEventCursorStore,
    CodexAgentEventEpochConflictError,
)
from src.infrastructure.codex.codex_connection_registry import (
    CodexConnectionLease,
    CodexConnectionRegistry,
)
from src.infrastructure.codex.codex_connection_session import CodexDuplexConnectionSession
from src.infrastructure.codex.codex_host_actor import CodexHostActorRegistry
from src.infrastructure.codex.codex_host_presence_adapter import CodexHostPresenceAdapter

COMMAND_RESULT_ID_FIELD: Final = "id"
COMMAND_RESULT_STATUS_FIELD: Final = "status"
COMMAND_RESULT_THREAD_FIELD: Final = "thread"
COMMAND_RESULT_TURN_FIELD: Final = "turn"
INTERNAL_EVENT_GAP_METHOD: Final = "internal/event.gap"

AgentHelloObserver = Callable[[CodexAgentHello, AgentDevicePrincipal], Awaitable[None]]
AgentCommandAckObserver = Callable[[CodexAgentCommandAck, AgentDevicePrincipal], Awaitable[None]]
AgentCommandResultObserver = Callable[
    [CodexAgentCommandResult, AgentDevicePrincipal], Awaitable[None]
]
AgentHeartbeatObserver = Callable[[CodexAgentHeartbeat, AgentDevicePrincipal], Awaitable[None]]
AgentSnapshotObserver = Callable[[CodexAgentStateSnapshot, AgentDevicePrincipal], Awaitable[None]]
AgentEventObserver = Callable[[CodexAgentRealtimeEvent, AgentDevicePrincipal], Awaitable[None]]
AgentEventBatchObserver = Callable[
    [tuple[CodexAgentRealtimeEvent, ...], AgentDevicePrincipal], Awaitable[None]
]
AgentApprovalObserver = Callable[[CodexAgentApprovalOpened, AgentDevicePrincipal], Awaitable[None]]
AgentDisconnectObserver = Callable[[UUID, AgentDevicePrincipal, datetime], Awaitable[None]]
AgentCompatibilityObserver = Callable[
    [UUID, AgentDevicePrincipal, CodexCommandAuthorization], Awaitable[None]
]


class CodexAgentGatewayHandler:
    """校验 v2 兼容 tuple，并向内部规范模型分派强类型消息。"""

    def __init__(
        self,
        *,
        principal: AgentDevicePrincipal,
        business_queue_capacity: int = 128,
        execution_lease_seconds: int = 35,
        history_windows: bool = False,
        content_budgets: AgentContentBudgets | None = None,
        business_queue_max_bytes: int = 16 * 1024 * 1024,
        connection_registry: CodexConnectionRegistry,
        actor_registry: CodexHostActorRegistry,
        compatibility_policy: CodexCompatibilityPolicy,
        contract_evaluation: bool = False,
        policy_provider: Callable[[], CodexRuntimeSettings],
        scope_provider: Callable[[], frozenset[str]],
        heartbeat_seconds: int,
        event_cursor_store: CodexAgentEventCursorStore,
        revocation_generation: int = 0,
        presence_adapter: CodexHostPresenceAdapter | None = None,
        active_host: CodexActiveHostService | None = None,
        instance_id: UUID | None = None,
        revocation_signal: CodexAgentRevocationSignalPort | None = None,
        shutdown_event: asyncio.Event | None = None,
        hello_observer: AgentHelloObserver | None = None,
        command_ack_observer: AgentCommandAckObserver | None = None,
        command_result_observer: AgentCommandResultObserver | None = None,
        heartbeat_observer: AgentHeartbeatObserver | None = None,
        snapshot_observer: AgentSnapshotObserver | None = None,
        event_observer: AgentEventObserver | None = None,
        event_batch_observer: AgentEventBatchObserver | None = None,
        approval_observer: AgentApprovalObserver | None = None,
        disconnect_observer: AgentDisconnectObserver | None = None,
        compatibility_observer: AgentCompatibilityObserver | None = None,
    ) -> None:
        self._hello_complete = asyncio.Event()
        self._business_queue: asyncio.Queue[
            tuple[
                DecodedAgentProtocolMessage | CodexAgentHeartbeat, CodexOutboundFrameSenderPort, int
            ]
        ] = asyncio.Queue(maxsize=business_queue_capacity)
        self._principal = principal
        self._connection_registry = connection_registry
        self._actor_registry = actor_registry
        self._compatibility_policy = compatibility_policy
        self._policy_provider = policy_provider
        self._scope_provider = scope_provider
        self._authorization: CodexCommandAuthorization | None = None
        self._evaluation: AppServerContractEvaluation | None = None
        self._contract_trusted = False
        self._policy_lock = asyncio.Lock()
        self._authorized_versions: tuple[str, frozenset[str]] | None = None
        self._heartbeat_seconds = heartbeat_seconds
        self._execution_lease_seconds = execution_lease_seconds
        self._history_windows = history_windows
        self._content_budgets = content_budgets
        self._business_queue_max_bytes = business_queue_max_bytes
        self._business_bytes = 0
        self._event_cursor_store = event_cursor_store
        self._revocation_generation = revocation_generation
        self._active_host = active_host
        self._command_sender: CodexExecutionCommandSender | None = None
        self._presence_adapter = presence_adapter
        self._instance_id = instance_id
        self._revocation_signal = revocation_signal
        self._shutdown_event = shutdown_event
        self._hello_observer = hello_observer or self._ignore_hello
        self._command_ack_observer = command_ack_observer or self._ignore_command_ack
        self._command_result_observer = command_result_observer or self._ignore_command_result
        self._heartbeat_observer = heartbeat_observer or self._ignore_heartbeat
        self._snapshot_observer = snapshot_observer or self._ignore_snapshot
        self._event_observer = event_observer or self._ignore_event
        self._event_batch_observer = event_batch_observer
        self._approval_observer = approval_observer or self._ignore_approval
        self._disconnect_observer = disconnect_observer or self._ignore_disconnect
        self._compatibility_observer = compatibility_observer or self._ignore_compatibility
        self._codec = AgentProtocolCodecRegistry(
            bounded_content=content_budgets is not None, contract_evaluation=contract_evaluation
        )
        self._lease: CodexConnectionLease | None = None
        self._allowed_commands: frozenset[str] = frozenset()
        self._agent_event_epoch: UUID | None = None
        self._last_event_seq = 0
        self._presence: CodexHostPresence | None = None
        self._revoking = False
        self._stopped = asyncio.Event()
        self._revocation_task: asyncio.Task[None] | None = None
        self._stop_generation: int | None = None

    @property
    def lease(self) -> CodexConnectionLease | None:
        """读取 hello 成功后建立的连接租约。"""

        return self._lease

    async def __call__(
        self,
        frame: CodexConnectionFrame,
        sender: CodexOutboundFrameSenderPort,
    ) -> None:
        """解码并处理一帧 Agent v2 产品协议。"""

        decoded = self._codec.decode(frame)
        if self._lease is None:
            await self._accept_hello(decoded, sender)
            self._hello_complete.set()
            return
        if decoded.protocol_version != self._lease.protocol_version:
            raise ValueError("Agent连接协商后不得切换协议版本。")
        self._verify_bound_host(decoded.v2.header.host_id)
        self._verify_bound_key(decoded.v2.header.key_id)
        if isinstance(decoded.v2.detail, (AgentHeartbeatV2Detail, AgentExecutionStoppedV2Detail)):
            await self._accept_v2(decoded.v2.detail, sender)
            return
        self._enqueue_business(
            decoded, sender, encoded_bytes=len(frame.model_dump_json().encode("utf-8"))
        )

    @property
    def hello_complete(self) -> bool:
        return self._hello_complete.is_set()

    def _enqueue_business(
        self,
        message: DecodedAgentProtocolMessage | CodexAgentHeartbeat,
        sender: CodexOutboundFrameSenderPort,
        *,
        encoded_bytes: int | None = None,
    ) -> None:
        model = message if isinstance(message, CodexAgentHeartbeat) else message.v2
        size = (
            encoded_bytes
            if encoded_bytes is not None
            else len(model.model_dump_json().encode("utf-8"))
        )
        if self._business_bytes + size > self._business_queue_max_bytes:
            raise CodexConnectionSlowConsumerError("Agent业务处理字节容量已满。")
        try:
            self._business_queue.put_nowait((message, sender, size))
            self._business_bytes += size
        except asyncio.QueueFull as exc:
            raise CodexConnectionSlowConsumerError("Agent业务处理容量已满。") from exc

    async def run_business(self) -> None:
        """按序应用业务消息，控制读取不等待投影/数据库。"""
        while True:
            message, sender, size = await self._business_queue.get()
            try:
                if self._revoking:
                    continue
                if isinstance(message, CodexAgentHeartbeat):
                    await self._heartbeat_observer(message, self._principal)
                else:
                    await self._accept_v2(message.v2.detail, sender)
            finally:
                self._business_bytes -= size
                self._business_queue.task_done()

    async def close(self) -> None:
        """释放当前代次的 registry 租约。"""

        if self._revocation_task is not None:
            self._revocation_task.cancel()
            await asyncio.gather(self._revocation_task, return_exceptions=True)
        while not self._business_queue.empty():
            _, _, size = self._business_queue.get_nowait()
            self._business_bytes -= size
            self._business_queue.task_done()
        lease, presence = self._lease, self._presence
        self._lease = None
        self._presence = None
        if lease is None:
            return
        try:
            await self._connection_registry.unregister(lease)
        finally:
            try:
                if self._presence_adapter is not None and presence is not None:
                    await self._presence_adapter.release(presence)
            finally:
                await self._disconnect_observer(lease.host_id, self._principal, lease.connected_at)

    async def _accept_hello(
        self,
        decoded: DecodedAgentProtocolMessage,
        sender: CodexOutboundFrameSenderPort,
    ) -> None:
        if not isinstance(decoded.v2.detail, AgentHelloFields):
            raise ValueError("Agent连接首帧必须是v2 hello。")
        self._verify_bound_host(decoded.v2.header.host_id)
        self._verify_bound_key(decoded.v2.header.key_id)
        await self._accept_v2_hello(decoded.v2.detail, sender)

    async def _accept_v2_hello(
        self,
        hello: AgentHelloFields,
        sender: CodexOutboundFrameSenderPort,
    ) -> None:
        if self._active_host is not None and (
            not hello.execution_lease_supported or hello.lease_request_id is None
        ):
            raise PermissionError("Agent 不支持账号执行租约，请安装新版 Agent。")
        host_id = UUID(self._principal.host_id)
        self._evaluation = self._evaluate_connection(hello)
        active = self._active_host is None or await self._active_host.permits(
            self._principal.owner_subject_id, host_id
        )
        compatibility = await self._authorize(active)
        decision = (
            CodexCompatibilityDecision.BLOCKED
            if compatibility.state == CodexCompatibilityState.SAVED_DATA_ONLY
            else CodexCompatibilityDecision.COMPATIBLE
        )
        if self._content_budgets is not None:
            if (
                not isinstance(hello, (AgentBoundedHelloV2Detail, AgentContractHelloV2Detail))
                or hello.content_budgets is None
            ):
                raise ValueError("有界连接必须声明接收能力。")
            self._content_budgets = self._content_budgets.intersect(hello.content_budgets)
            if isinstance(sender, CodexDuplexConnectionSession):
                sender.restrict_message_limit(self._content_budgets.max_receive_message_bytes)
        internal_hello = CodexAgentHello(
            host_id=host_id,
            agent_version=hello.agent_version,
            codex_version=hello.codex_version,
            agent_protocol_version=CodexConnectionProtocolVersion.V2.value,
            app_server_schema_digest=hello.app_server_schema_digest,
            capabilities={
                "items": [item.model_dump(mode="json") for item in hello.capabilities],
                "model_ids": list(hello.model_ids),
                "reasoning_efforts": list(hello.reasoning_efforts),
                "model_catalog": hello.model_catalog.model_dump(mode="json"),
                "app_server_instance_id": hello.app_server_instance_id,
                "runtime_status": (
                    hello.runtime_status.model_dump(mode="json")
                    if hello.runtime_status is not None
                    else None
                ),
                "sandbox_modes": [item.value for item in hello.sandbox_modes],
                "approval_policies": [item.value for item in hello.approval_policies],
            },
        )
        lease = await self._register(
            host_id,
            sender,
            protocol_version=CodexConnectionProtocolVersion.V2,
            decision=decision,
        )
        if self._presence_adapter is not None:
            if self._instance_id is None:
                raise RuntimeError("Codex presence缺少API实例标识。")
            self._presence = await self._presence_adapter.acquire(
                CodexHostPresenceOwner(
                    instance_id=self._instance_id,
                    host_id=host_id,
                    connection_epoch=lease.epoch,
                    revocation_generation=self._revocation_generation,
                )
            )
        self._agent_event_epoch = hello.agent_event_epoch
        self._last_event_seq = await self._event_cursor_store.load_or_start(
            host_id=host_id,
            event_epoch=hello.agent_event_epoch,
        )
        if lease.disconnected.is_set():
            raise ConnectionError("Agent握手已被新连接接管。")
        await self._hello_observer(internal_hello, self._principal)
        await self._publish_authorization(compatibility)
        hello_ack_detail: (
            AgentHelloAckV2Detail | AgentBoundedHelloAckV2Detail | AgentContractHelloAckV2Detail
        )
        if self._content_budgets is not None:
            hello_ack_detail = AgentBoundedHelloAckV2Detail(
                content_budgets=self._content_budgets,
                connection_epoch=lease.epoch,
                heartbeat_seconds=self._heartbeat_seconds,
                revocation_generation=self._revocation_generation,
                acknowledged_event_epoch=hello.agent_event_epoch,
                after_seq=self._last_event_seq,
            )
        else:
            hello_ack_detail = AgentHelloAckV2Detail(
                connection_epoch=lease.epoch,
                heartbeat_seconds=self._heartbeat_seconds,
                revocation_generation=self._revocation_generation,
                acknowledged_event_epoch=hello.agent_event_epoch,
                after_seq=self._last_event_seq,
            )
        if isinstance(hello, AgentContractHelloV2Detail):
            settings = self._policy_provider()
            hello_ack_detail = AgentContractHelloAckV2Detail(
                **hello_ack_detail.model_dump(exclude={"kind"}),
                minimum_codex_version=settings.minimum_codex_version,
                blocked_codex_versions=tuple(sorted(settings.blocked_codex_versions)),
                digest_trusted=self._contract_trusted,
                allowed_commands=tuple(sorted(self._allowed_commands)),
            )
        await sender.send(
            self._codec.encode_v2(
                host_id=host_id,
                message_id=uuid4(),
                detail=hello_ack_detail,
            )
        )
        await self._send_execution_lease(sender, hello.lease_request_id)

    async def _send_execution_lease(
        self, sender: CodexOutboundFrameSenderPort, request_id: UUID | None
    ) -> None:
        if self._active_host is None:
            return
        state = await self._active_host.reconcile(self._principal.owner_subject_id)
        host_id = UUID(self._principal.host_id)
        active = not self._revoking and state.active_host_id == host_id
        async with self._policy_lock:
            await self._publish_authorization(await self._authorize(active))
        if self._revoking:
            self._stop_generation = state.version
        await sender.send(
            self._codec.encode_v2(
                host_id=host_id,
                message_id=uuid4(),
                detail=AgentExecutionLeaseV2Detail(
                    generation=state.version,
                    enabled=not self._revoking and state.active_host_id == host_id,
                    request_id=request_id,
                    valid_for_seconds=self._execution_lease_seconds,
                ),
            )
        )

    async def _register(
        self,
        host_id: UUID,
        sender: CodexOutboundFrameSenderPort,
        *,
        protocol_version: CodexConnectionProtocolVersion,
        decision: CodexCompatibilityDecision,
    ) -> CodexConnectionLease:
        command_sender = (
            CodexExecutionCommandSender(
                sender,
                self._active_host,
                self._principal,
                allowed_commands=self._commands_for_send,
                bounded_content=self._content_budgets is not None,
            )
            if self._active_host is not None
            else sender
        )
        if isinstance(command_sender, CodexExecutionCommandSender):
            self._command_sender = command_sender
        lease = await self._connection_registry.register(
            host_id,
            command_sender,
            shutdown_event=self._shutdown_event,
            protocol_version=protocol_version,
            compatibility_decision=decision,
            allowed_commands=self._allowed_commands,
            on_policy_reload=self.refresh_policy,
            history_windows=self._history_windows,
            content_budgets=self._content_budgets,
            on_revoke=lambda: self._revoke_execution(sender),
        )
        self._lease = lease
        return lease

    async def _revoke_execution(self, sender: CodexOutboundFrameSenderPort) -> None:
        """撤销立即关闭准入；已认证会话仅保留停止回执的有界窗口。"""
        self._revoking = True
        self._stopped.clear()
        if self._active_host is None or self._lease is None:
            return
        host_id = UUID(self._principal.host_id)
        await self._active_host.revoke(self._principal.owner_subject_id, host_id)
        try:
            await self._send_execution_lease(sender, None)
            await asyncio.wait_for(self._stopped.wait(), timeout=15)
        except (ConnectionError, TimeoutError):
            # 停止确认丢失时仍关闭旧资格；由 active-host 的完整许可期限收尾。
            return

    def _evaluate_connection(self, hello: AgentHelloFields) -> AppServerContractEvaluation:
        policy = self._compatibility_policy
        contract = policy.contract
        if not contract:
            raise ValueError("控制面未加载产品契约。")
        codes = frozenset(c.code for c in hello.capabilities)
        if isinstance(hello, AgentContractHelloV2Detail):
            report = hello.contract_evaluation
            if report.observed_codex_version != hello.codex_version:
                raise ValueError("契约证据与 CLI 版本不一致。")
            verified = frozenset(report.verified_capabilities)
            digest = report.used_contract_digest
            reasons = report.degradation_reasons
            cap = report.evaluation_state
            self._contract_trusted = digest in contract.accepted_digests and (
                digest != contract.contract_digest
                or report.evaluator_version == contract.evaluator_version
            )
            if not self._contract_trusted and digest == contract.contract_digest:
                verified = frozenset()
                reasons = ("contract.evaluator_untrusted",)
        else:
            legacy = policy.evaluate_connection(
                CodexConnectionCompatibilityTuple(
                    codex_version=hello.codex_version,
                    agent_protocol_version=CodexConnectionProtocolVersion.V2.value,
                    app_server_schema_digest=hello.app_server_schema_digest,
                    capabilities=codes,
                )
            )
            ok = legacy.decision == CodexCompatibilityDecision.COMPATIBLE
            cap = (
                CodexCompatibilityState.COMPATIBLE
                if ok
                else CodexCompatibilityState.SAVED_DATA_ONLY
            )
            verified = frozenset(m.capability_id for m in contract.methods) if ok else frozenset()
            reasons = () if ok else (legacy.reason.value,)
            digest = contract.contract_digest
        if hello.app_server_state != "ready" or cap == CodexCompatibilityState.SAVED_DATA_ONLY:
            verified = frozenset()
            reasons = reasons or ("runtime_unavailable",)
        elif cap == CodexCompatibilityState.ONLINE_READ_VERIFIED:
            verified = verified - {"write_core"}
        result = policy.from_capabilities(contract, verified, hello.codex_version, reasons)
        allowed = {
            p.command.value
            for p in CodexProductCommandCatalog().build()
            if p.required_capability in codes
        }
        if self._content_budgets is not None and "thread.read" in allowed:
            allowed.add("content.read")
        return replace(
            result,
            used_contract_digest=digest,
            allowed_commands=result.allowed_commands.intersection(allowed),
        )

    def _commands_for_send(self) -> frozenset[str]:
        # 热更通知到达时可能仍在等待租约或用户范围查询。
        settings = self._policy_provider()
        if self._revoking or self._authorized_versions != (
            settings.minimum_codex_version,
            settings.blocked_codex_versions,
        ):
            return frozenset()
        return self._allowed_commands

    async def _authorize(self, active: bool) -> CodexCommandAuthorization:
        contract = self._compatibility_policy.contract
        if self._evaluation is None or contract is None:
            raise ValueError("缺少契约证据。")
        scopes = await asyncio.to_thread(self._scope_provider)
        settings = self._policy_provider()
        result = self._compatibility_policy.resolve_allowed_commands(
            self._evaluation,
            accepted_digests=contract.accepted_digests,
            minimum_codex_version=settings.minimum_codex_version,
            blocked_codex_versions=settings.blocked_codex_versions,
            user_scopes=scopes,
            execution_lease_active=active,
        )
        self._authorized_versions = (
            settings.minimum_codex_version,
            settings.blocked_codex_versions,
        )
        self._allowed_commands = result.allowed_commands
        if self._lease:
            self._lease.allowed_commands = result.allowed_commands
        return result

    async def _publish_authorization(self, result: CodexCommandAuthorization) -> None:
        lease = self._lease
        if lease and not lease.disconnected.is_set() and result != self._authorization:
            await self._compatibility_observer(lease.host_id, self._principal, result)
            self._authorization = result

    async def refresh_policy(self) -> None:
        async with self._policy_lock:
            lease = self._lease
            if lease is None or lease.disconnected.is_set():
                return
            active = self._active_host is None or await self._active_host.permits(
                self._principal.owner_subject_id, lease.host_id
            )
            result = await self._authorize(active)
            await self._publish_authorization(result)
            # 心跳也会重算权限。以本次握手的结构证据为准，不能靠投影是否刚变化判断。
            if result.state == CodexCompatibilityState.SAVED_DATA_ONLY and (
                self._evaluation is not None
                and (
                    self._evaluation.state != CodexCompatibilityState.SAVED_DATA_ONLY
                    or any(
                        r in {"version.blocked", "version.below_minimum"}
                        for r in self._evaluation.degradation_reasons
                    )
                )
            ):
                lease.close(1012, "server_restart")

    async def _accept_v2(
        self,
        detail: AgentProtocolV2Detail,
        sender: CodexOutboundFrameSenderPort,
    ) -> None:
        host_id = UUID(self._principal.host_id)
        if isinstance(detail, AgentExecutionStoppedV2Detail):
            if self._active_host is not None:
                await self._active_host.acknowledge_stopped(
                    self._principal.owner_subject_id, host_id, detail.generation
                )
            if self._revoking and detail.generation == self._stop_generation:
                self._stopped.set()
            return
        if isinstance(detail, AgentHeartbeatV2Detail):
            if self._revoking:
                return
            if self._revocation_signal is not None:
                current_generation = await self._revocation_signal.read_generation(host_id)
                if current_generation != self._revocation_generation:
                    if self._revocation_task is None:
                        self._revocation_task = asyncio.create_task(
                            self._connection_registry.revoke(host_id)
                        )
                    return
            if detail.revocation_generation != self._revocation_generation:
                raise PermissionError("Agent撤销代次与当前连接身份不一致。")
            if self._presence_adapter is not None and self._presence is not None:
                renewed = await self._presence_adapter.renew(self._presence)
                if renewed is None:
                    current = await self._presence_adapter.read(host_id)
                    if current is not None and current.owner != self._presence.owner:
                        raise PermissionError("Agent连接已被另一个实例接管。")
                    raise CodexConnectionPresenceExpiredError("Agent presence已过期，重新建链。")
                self._presence = renewed
            if self._lease is None or detail.connection_epoch != self._lease.epoch:
                raise PermissionError("Agent心跳连接代次已失效。")
            await self._send_execution_lease(sender, detail.lease_request_id)
            self._enqueue_business(
                CodexAgentHeartbeat(
                    host_id=host_id,
                    connection_epoch=detail.connection_epoch,
                    app_server_instance_id=(
                        str(detail.app_server_instance_id)
                        if detail.app_server_instance_id
                        else None
                    ),
                    sent_at=datetime.now(UTC),
                ),
                sender,
            )
            return
        if isinstance(detail, AgentCommandAckV2Detail):
            await self._accept_command_ack(
                CodexAgentCommandAck(
                    command_id=detail.command_id,
                    operation_id=detail.operation_id,
                    state=detail.state,
                    replayed=detail.replayed,
                    recovery_required=detail.recovery_required,
                )
            )
            return
        if isinstance(detail, AgentCommandResultV2Detail):
            await self._accept_command_result(
                CodexAgentCommandResult(
                    command_id=detail.command_id,
                    operation_id=detail.operation_id,
                    outcome=detail.outcome,
                    result=(
                        self._to_v1_command_result(detail.result, detail.reference)
                        if detail.result is not None or detail.reference is not None
                        else None
                    ),
                    error_code=detail.error_code,
                    error_message=detail.error_summary,
                )
            )
            return
        if isinstance(detail, AgentStateSnapshotV2Detail):
            await self._snapshot_observer(
                self._to_v1_snapshot(host_id, detail),
                self._principal,
            )
            if self._command_sender is not None and detail.continuation_token is None:
                self._command_sender.confirm_ready(detail.execution_generation)
            return

        if isinstance(detail, AgentEventBatchV2Detail):
            await self._accept_event_batch(host_id, detail, sender)
            return
        raise ValueError("Agent发送了不受支持的v2消息类型。")

    def _to_v1_command_result(
        self,
        payload: AgentCommandResultPayload | None,
        reference: AgentCommandResultReference | None,
    ) -> dict[str, JsonValue]:
        """把 v2 强类型结果映射为应用层冻结的官方字段形态。"""

        result: dict[str, JsonValue] = {}
        if isinstance(payload, AgentContentReadCommandResult):
            return {"contentChunk": payload.chunk.model_dump(mode="json")}
        if payload is not None and not isinstance(payload, AgentThreadReadCommandResult):
            raise ValueError("未知命令结果类型。")
        if isinstance(payload, AgentThreadReadCommandResult):
            snapshot = payload.snapshot
            # 应用层历史读取优先消费此冻结产品快照，与实时 typed event
            # 使用同一归一化路径；下方兼容字段服务内部既有消费方。
            result["productThreadRead"] = cast(JsonValue, snapshot.model_dump(mode="json"))
            result[COMMAND_RESULT_THREAD_FIELD] = {
                "id": snapshot.thread.thread_id,
                "name": snapshot.thread.display_name,
                "preview": snapshot.thread.display_name,
                "modelProvider": snapshot.thread.model_provider,
                "status": snapshot.thread.status,
                "createdAt": snapshot.thread.created_at,
                "updatedAt": snapshot.thread.updated_at,
                "turns": [
                    {
                        "id": turn.turn_id,
                        "status": turn.status,
                        "startedAt": turn.started_at,
                        "completedAt": turn.completed_at,
                        "error": (
                            {"message": turn.error_message}
                            if turn.error_message is not None
                            else None
                        ),
                        "items": [self._to_v1_timeline_item(item) for item in turn.items],
                    }
                    for turn in snapshot.turns
                ],
            }
            result["historyStatus"] = snapshot.history_status
            if snapshot.history_window is not None:
                result["historyWindow"] = snapshot.history_window.model_dump(mode="json")
        if reference is None:
            return result
        if reference.upstream_thread_id is not None and COMMAND_RESULT_THREAD_FIELD not in result:
            result[COMMAND_RESULT_THREAD_FIELD] = {
                COMMAND_RESULT_ID_FIELD: reference.upstream_thread_id,
            }
        if reference.upstream_turn_id is not None:
            result[COMMAND_RESULT_TURN_FIELD] = {
                COMMAND_RESULT_ID_FIELD: reference.upstream_turn_id,
            }
        if reference.status is not None:
            result[COMMAND_RESULT_STATUS_FIELD] = reference.status
        return result

    def _to_v1_timeline_item(
        self,
        item: AppServerProductTimelineItem,
    ) -> dict[str, JsonValue]:
        """恢复 CodexProtocolMapper 已冻结的官方 item 字段名。"""

        if isinstance(item, AppServerUserMessageItem):
            return {
                "id": item.item_id,
                "type": "userMessage",
                "clientId": str(item.client_operation_id) if item.client_operation_id else None,
                "content": [{"type": "text", "text": item.text}],
            }
        if isinstance(item, AppServerAgentMessageItem):
            return {"id": item.item_id, "type": "agentMessage", "text": item.text}
        if isinstance(item, AppServerPlanItem):
            return {"id": item.item_id, "type": "plan", "text": item.explanation}
        if isinstance(item, AppServerCommandItem):
            return {
                "id": item.item_id,
                "type": "commandExecution",
                "command": item.command,
                "aggregatedOutput": item.output,
                "exitCode": item.exit_code,
                "status": item.status,
            }
        if isinstance(item, AppServerDiffItem):
            return {
                "id": item.item_id,
                "type": "fileChange",
                "status": item.status,
                "changes": [
                    {
                        "path": change.old_path or change.path,
                        "kind": {
                            "type": (
                                "add"
                                if change.change_kind == "added"
                                else "delete"
                                if change.change_kind == "deleted"
                                else "update"
                            ),
                            "move_path": change.path if change.old_path else None,
                        },
                        "diff": change.diff,
                    }
                    for change in item.changes
                ],
            }
        if isinstance(item, AppServerContextCompactionItem):
            return {"id": item.item_id, "type": "contextCompaction"}
        return {
            "id": item.item_id,
            "type": "notice",
            "label": item.label,
            "text": item.text,
        }

    async def _accept_event_batch(
        self,
        host_id: UUID,
        batch: AgentEventBatchV2Detail,
        sender: CodexOutboundFrameSenderPort,
    ) -> None:
        if self._agent_event_epoch != batch.agent_event_epoch:
            raise ValueError("Agent事件批次epoch与hello不一致。")
        first_record = batch.events[0]
        if batch.first_seq > self._last_event_seq + 1 and not isinstance(
            first_record.detail,
            AgentGapEventDetail,
        ):
            raise ValueError("Agent事件批次存在未声明的序号缺口。")
        lease = self._read_lease()
        if lease.disconnected.is_set():
            raise ConnectionError("Agent事件连接已被替换。")
        records = tuple(record for record in batch.events if record.seq > self._last_event_seq)
        events = tuple(self._to_realtime_event(host_id, record) for record in records)
        if self._event_batch_observer is not None and events:
            # v2 批次必须在推进 ACK 前作为一个有序边界交给控制面，避免重新逐条 fan-out。
            await self._event_batch_observer(events, self._principal)
        for record, event in zip(records, events, strict=True):
            if self._event_batch_observer is None:
                if isinstance(record.detail, AgentApprovalOpenedEventDetail):
                    approval = record.detail.approval
                    await self._approval_observer(
                        CodexAgentApprovalOpened(
                            approval_id=approval.approval_id,
                            host_id=host_id,
                            app_server_instance_id=str(approval.app_server_instance_id),
                            approval_kind=CodexApprovalKind(approval.approval_kind),
                            thread_id=approval.thread_id,
                            turn_id=approval.turn_id,
                            item_id=approval.item_id,
                            risk_level=approval.display.risk_level,
                            payload_digest=approval.payload_digest,
                            version=approval.version,
                            display_summary=approval.display,
                            expires_at=approval.expires_at,
                        ),
                        self._principal,
                    )
                await self._event_observer(event, self._principal)
            if lease.disconnected.is_set():
                raise ConnectionError("Agent事件连接已被替换。")
            try:
                self._last_event_seq = await self._event_cursor_store.advance(
                    host_id=host_id,
                    event_epoch=batch.agent_event_epoch,
                    after_seq=record.seq,
                )
            except CodexAgentEventEpochConflictError:
                if self._shutdown_event is not None:
                    self._shutdown_event.set()
                raise
        await sender.send(
            self._codec.encode_v2(
                host_id=host_id,
                message_id=uuid4(),
                detail=self._build_event_ack(batch),
            )
        )

    def _to_realtime_event(
        self,
        host_id: UUID,
        record: AgentEventRecord,
    ) -> CodexAgentRealtimeEvent:
        """把已校验的 v2 record 转换为控制面唯一消费的强类型事件。"""

        return CodexAgentRealtimeEvent(
            host_id=host_id,
            app_server_instance_id=str(record.app_server_instance_id),
            occurred_at=record.occurred_at,
            method=self._to_v1_event_method(record.detail),
            params=self._to_v1_event_params(record.detail),
            detail=record.detail,
            connection_epoch=self._read_lease().epoch,
            source_epoch=record.agent_event_epoch,
            source_seq=record.seq,
        )

    def _to_v1_event_params(self, detail: AgentEventDetail) -> dict[str, JsonValue]:
        """把 v2 event detail 映射到现有应用层事件字段。"""

        if isinstance(detail, AgentGapEventDetail):
            return {
                "snapshotRequired": detail.snapshot_required,
                "firstAvailableSeq": detail.first_available_seq,
            }
        if isinstance(detail, AgentThreadChangedEventDetail):
            thread = detail.thread
            return {
                "thread": {
                    "id": thread.thread_id,
                    "name": thread.display_name,
                    "preview": thread.display_name,
                    "modelProvider": thread.model_provider,
                    "status": thread.status,
                    "createdAt": thread.created_at,
                    "updatedAt": thread.updated_at,
                    "turns": [],
                },
                "threadId": thread.thread_id,
                "status": thread.status,
            }
        if isinstance(detail, AgentThreadMetadataChangedEventDetail):
            params: dict[str, JsonValue] = {"threadId": detail.thread_id}
            if detail.display_name is not None:
                params["threadName"] = detail.display_name
            if detail.archived is not None:
                params["archived"] = detail.archived
            return params
        if isinstance(detail, AgentTurnChangedEventDetail):
            return {
                "threadId": detail.thread_id,
                "turnId": detail.turn_id,
                "turn": {"id": detail.turn_id, "status": detail.status},
            }
        if isinstance(detail, AgentItemChangedEventDetail):
            return {
                "threadId": detail.thread_id,
                "turnId": detail.turn_id,
                "item": self._to_v1_timeline_item(detail.item),
            }
        if isinstance(detail, AgentItemDeltaEventDetail):
            return {
                "threadId": detail.thread_id,
                "turnId": detail.turn_id,
                "itemId": detail.item_id,
                "delta": detail.delta,
            }
        if isinstance(detail, AgentPlanChangedEventDetail):
            return {
                "threadId": detail.thread_id,
                "turnId": detail.turn_id,
                "explanation": detail.explanation,
                "plan": [item.model_dump(mode="json") for item in detail.steps],
            }
        if isinstance(detail, AgentDiffChangedEventDetail):
            return {
                "threadId": detail.thread_id,
                "turnId": detail.turn_id,
                "diff": detail.unified_diff,
            }
        return cast(dict[str, JsonValue], detail.model_dump(mode="json"))

    def _to_v1_event_method(self, detail: AgentEventDetail) -> str:
        """恢复应用层审核过的官方 notification method。"""

        if isinstance(detail, AgentGapEventDetail):
            return INTERNAL_EVENT_GAP_METHOD
        if isinstance(
            detail,
            (
                AgentThreadChangedEventDetail,
                AgentThreadMetadataChangedEventDetail,
                AgentTurnChangedEventDetail,
                AgentItemChangedEventDetail,
                AgentItemDeltaEventDetail,
            ),
        ):
            return detail.method.value
        if isinstance(detail, AgentPlanChangedEventDetail):
            return AppServerNotificationName.TURN_PLAN_UPDATED.value
        if isinstance(detail, AgentDiffChangedEventDetail):
            return AppServerNotificationName.TURN_DIFF_UPDATED.value
        return detail.kind

    def _build_event_ack(
        self,
        batch: AgentEventBatchV2Detail,
    ) -> AgentEventAckV2Detail:
        return AgentEventAckV2Detail(
            agent_event_epoch=batch.agent_event_epoch,
            after_seq=self._last_event_seq,
        )

    async def _accept_command_ack(self, ack: CodexAgentCommandAck) -> None:
        await self._actor_registry.get(self._read_lease().host_id).accept_ack(ack)
        await self._command_ack_observer(ack, self._principal)

    async def _accept_command_result(self, result: CodexAgentCommandResult) -> None:
        await self._actor_registry.get(self._read_lease().host_id).accept_result(result)
        await self._command_result_observer(result, self._principal)

    def _to_v1_snapshot(
        self,
        host_id: UUID,
        snapshot: AgentStateSnapshotV2Detail,
    ) -> CodexAgentStateSnapshot:
        return CodexAgentStateSnapshot(
            host_id=host_id,
            app_server_instance_id=str(snapshot.app_server_instance_id),
            workspaces=[
                CodexAgentWorkspaceSnapshot(
                    key=item.workspace_key,
                    display_name=item.display_name,
                    repo_fingerprint=item.repo_fingerprint,
                    default_branch=item.default_branch,
                    allow_write=item.allow_write,
                    execution_preferences=item.execution_preferences,
                )
                for item in snapshot.workspaces
            ],
            threads=[
                AgentConversationSnapshotDetail(
                    thread_id=item.thread_id,
                    workspace_key=item.workspace_key,
                    display_name=item.display_name,
                    title_source=item.title_source,
                    model_id=item.model_id,
                    model_provider=item.model_provider,
                    status=item.status,
                    active_turn_id=item.active_turn_id,
                    archived=item.archived,
                    created_at=item.created_at,
                    recency_at=item.recency_at,
                )
                for item in snapshot.threads
            ],
            omitted_thread_workspace_keys=[],
            pending_commands=[item.model_dump(mode="json") for item in snapshot.pending_commands],
            captured_at=snapshot.captured_at,
        )

    def _verify_bound_host(self, host_id: UUID) -> None:
        if str(host_id) != self._principal.host_id:
            raise PermissionError("Agent消息host_id与设备凭据不匹配。")

    def _verify_bound_key(self, key_id: UUID | None) -> None:
        """校验 v2 hello 使用的设备 key 与一次性票据一致。"""

        if key_id is None or str(key_id) != self._principal.credential_id:
            raise PermissionError("Agent消息key_id与一次性连接票据不匹配。")

    def _read_lease(self) -> CodexConnectionLease:
        if self._lease is None:
            raise RuntimeError("Agent连接尚未完成hello。")
        return self._lease

    async def _ignore_hello(
        self,
        _hello: CodexAgentHello,
        _principal: AgentDevicePrincipal,
    ) -> None:
        return None

    async def _ignore_command_ack(
        self,
        _ack: CodexAgentCommandAck,
        _principal: AgentDevicePrincipal,
    ) -> None:
        return None

    async def _ignore_command_result(
        self,
        _result: CodexAgentCommandResult,
        _principal: AgentDevicePrincipal,
    ) -> None:
        return None

    async def _ignore_heartbeat(
        self,
        _heartbeat: CodexAgentHeartbeat,
        _principal: AgentDevicePrincipal,
    ) -> None:
        return None

    async def _ignore_snapshot(
        self,
        _snapshot: CodexAgentStateSnapshot,
        _principal: AgentDevicePrincipal,
    ) -> None:
        return None

    async def _ignore_event(
        self,
        _event: CodexAgentRealtimeEvent,
        _principal: AgentDevicePrincipal,
    ) -> None:
        return None

    async def _ignore_approval(
        self,
        _approval: CodexAgentApprovalOpened,
        _principal: AgentDevicePrincipal,
    ) -> None:
        return None

    async def _ignore_disconnect(
        self,
        _host_id: UUID,
        _principal: AgentDevicePrincipal,
        _connection_started_at: datetime,
    ) -> None:
        return None

    async def _ignore_compatibility(
        self,
        _host_id: UUID,
        _principal: AgentDevicePrincipal,
        _compatibility: CodexCommandAuthorization,
    ) -> None:
        return None


class CodexExecutionCommandSender:
    """所有 actor 命令的统一执行栅栏，包括不进入 outbox 的读取请求。"""

    def __init__(
        self,
        sender: CodexOutboundFrameSenderPort,
        active_host: CodexActiveHostService,
        principal: AgentDevicePrincipal,
        *,
        bounded_content: bool = False,
        allowed_commands: Callable[[], frozenset[str]],
    ) -> None:
        self._allowed_commands = allowed_commands
        self._sender = sender
        self._active_host = active_host
        self._principal = principal
        self._codec = AgentProtocolCodecRegistry(bounded_content=bounded_content)
        self._confirmed_generation: int | None = None

    def confirm_ready(self, generation: int | None) -> None:
        """当前 Agent 已取得租约、启动执行进程并成功同步项目，才允许投递。"""
        self._confirmed_generation = generation

    async def send(self, frame: CodexConnectionFrame) -> None:
        decoded = self._codec.decode(frame)
        if not isinstance(decoded.v2.detail, AgentCommandV2Detail):
            raise PermissionError("执行通道只接受带租约的 v2 命令。")
        state = await self._active_host.reconcile(self._principal.owner_subject_id)
        command = decoded.v2.detail
        if AgentCommandV2Mapper.command_type(command.detail) not in self._allowed_commands():
            raise PermissionError("命令在发送前已失去授权。")
        if self._confirmed_generation != state.version:
            raise CodexHostOfflineError("电脑正在建立执行环境，命令将在就绪后投递。")
        if str(state.active_host_id) != self._principal.host_id or (
            command.header.execution_generation is not None
            and command.header.execution_generation != state.version
        ):
            raise CodexHostOfflineError("当前电脑已经失去账号执行资格。")
        header = command.header.model_copy(update={"execution_generation": state.version})
        await self._sender.send(
            self._codec.encode_v2(
                host_id=decoded.v2.header.host_id,
                message_id=decoded.v2.header.message_id,
                detail=command.model_copy(update={"header": header}),
            )
        )
