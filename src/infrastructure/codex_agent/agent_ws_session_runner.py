"""Agent WSS 会话建链、一次性票据获取、握手重连退避与心跳发送运行器。"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

from httpx import HTTPStatusError, TransportError
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake
from websockets.typing import Subprotocol

from src.application.ports.agent_connection_ticket_provider_port import (
    AgentConnectionTicketProviderPort,
)
from src.core.codex_contract.agent_connection_contract import AgentConnectionIssue
from src.core.codex_contract.agent_content_contract import AgentContentBudgets
from src.core.codex_contract.agent_protocol_v2_contract import (
    AgentBoundedHelloV2Detail,
    AgentContractEvaluationDetail,
    AgentContractHelloV2Detail,
    AgentHeartbeatV2Detail,
    AgentHelloV2Detail,
)
from src.core.codex_contract.agent_runtime_health_contract import AgentRuntimeStatus
from src.core.codex_contract.app_server_used_contract import AppServerContractEvaluation
from src.core.codex_contract.connection_session_contract import (
    CODEX_BOUNDED_CONTENT_SUBPROTOCOL,
    CODEX_BOUNDED_CONTRACT_SUBPROTOCOL,
    CODEX_CONTRACT_EVALUATION_SUBPROTOCOL,
    CODEX_HISTORY_WINDOW_SUBPROTOCOL,
    CODEX_LEASE_CONTINUITY_SUBPROTOCOL,
    CodexConnectionEnd,
    CodexConnectionFrame,
    CodexConnectionTransportClosed,
    CodexConnectionTransportPort,
    CodexInboundFrameHandler,
    CodexOutboundFrameSenderPort,
)
from src.core.codex_contract.host_contract import CodexApprovalPolicy, CodexSandboxMode
from src.core.codex_contract.model_catalog_contract import CodexModelCatalog
from src.infrastructure.codex.agent_protocol_codec import AgentProtocolCodecRegistry
from src.infrastructure.codex.codex_connection_session import (
    CodexConnectionSessionPolicy,
    CodexDuplexConnectionSession,
)
from src.infrastructure.codex_agent.agent_app_server_coordinator import AgentGenerationFence
from src.infrastructure.codex_agent.agent_configuration import CodexHostAgentSettings
from src.infrastructure.codex_agent.agent_connection_policy import (
    AgentControlConnectionPolicy,
    AgentExecutionStopReason,
)
from src.infrastructure.codex_agent.agent_network_policy import AgentNetworkPolicy
from src.infrastructure.codex_agent.app_server_process_supervisor import AppServerProcessHandle

_SYSTEM_RANDOM = secrets.SystemRandom()
AGENT_RETRY_MIN_WAIT_SECONDS: Final[float] = 0.01
DEFAULT_HANDSHAKE_WAIT_TIMEOUT_SECONDS: Final[float] = 10.0


class AgentWebSocketTransport(CodexConnectionTransportPort):
    """websockets 16 客户端到长期会话传输端口的适配器。"""

    def __init__(self, connection: ClientConnection) -> None:
        self._connection = connection

    async def receive_text(self) -> str:
        """只接受产品协议文本帧。"""

        try:
            payload = await self._connection.recv()
        except ConnectionClosed as exc:
            raise self._closed_error(exc) from exc
        if not isinstance(payload, str):
            raise ValueError("Agent控制通道不接受二进制帧。")
        return payload

    async def send_text(self, payload: str) -> None:
        """发送一个完整产品协议文本帧。"""

        try:
            await self._connection.send(payload)
        except ConnectionClosed as exc:
            raise self._closed_error(exc) from exc

    @staticmethod
    def _closed_error(exc: ConnectionClosed) -> CodexConnectionTransportClosed:
        code = exc.rcvd.code if exc.rcvd is not None else None
        error = CodexConnectionTransportClosed(f"控制面WebSocket已关闭(code={code})。")
        error.close_code = code
        peer_reason = exc.rcvd.reason if exc.rcvd is not None else ""
        error.reason_code = (
            peer_reason
            if peer_reason
            in {
                "hello_timeout",
                "send_timeout",
                "presence_expired",
                "renewal_response_timeout",
                "overloaded",
                "transport_failed",
                "authorization_rejected",
                "protocol_invalid",
                "message_too_large",
            }
            else "remote_close"
        )
        return error

    async def close(self, *, code: int, reason: str) -> None:
        """关闭 WebSocket 客户端连接。"""

        await self._connection.close(code=code, reason=reason)


@dataclass(frozen=True, slots=True)
class NegotiatedWsSession:
    """已完成底层 WebSocket 握手与子协议协商的双向控制会话。"""

    session: CodexDuplexConnectionSession
    bounded_content: bool
    continuity_negotiated: bool
    content_budgets: AgentContentBudgets
    protocol_codec: AgentProtocolCodecRegistry
    connected_at: float


class AgentWsSessionRunner:
    """负责连接票据获取、WSS 握手、重连退避计算及应用层心跳发送。"""

    def __init__(
        self,
        *,
        settings: CodexHostAgentSettings,
        fence: AgentGenerationFence,
        network_policy: AgentNetworkPolicy,
        connection_ticket_provider: AgentConnectionTicketProviderPort | None,
        logger: logging.Logger,
    ) -> None:
        self._settings = settings
        self._fence = fence
        self._network = network_policy
        self._connection_ticket_provider = connection_ticket_provider
        self._logger = logger
        self._handshaking = False
        self._in_backoff = False

    @property
    def network_policy(self) -> AgentNetworkPolicy:
        return self._network

    @property
    def is_handshaking(self) -> bool:
        return self._handshaking

    def set_handshaking(self, value: bool) -> None:
        self._handshaking = value

    @property
    def is_in_backoff(self) -> bool:
        return self._in_backoff

    async def build_connection_request(self) -> tuple[str, dict[str, str]]:
        """为 Agent v2 构造一次性连接票据 WSS URL。"""

        key_id = self._settings.agent.key_id
        if key_id is None or self._connection_ticket_provider is None:
            raise ValueError("Agent v2连接缺少设备key或票据提供器。")
        issued = await self._connection_ticket_provider.issue(
            host_id=self._settings.agent.host_id,
            key_id=key_id,
        )
        parsed = urlsplit(self._settings.agent.control_plane_url)
        query = parse_qsl(parsed.query, keep_blank_values=True)
        query.append(("ticket", issued.ticket))
        return (
            urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
            ),
            {},
        )

    @asynccontextmanager
    async def open_session(
        self,
        *,
        attempt_id: str,
        allow_bounded_content: bool,
        inbound_handler: CodexInboundFrameHandler,
        on_phase_change: Callable[[str], None],
    ) -> AsyncIterator[NegotiatedWsSession]:
        """在单次建链预算内获取票据、建立 WSS 连接并创建双向会话。"""

        self._handshaking = True
        try:
            on_phase_change("ticket")
            connection_url, headers = await self.build_connection_request()
            on_phase_change("websocket")
            proxy = self._network.proxy_for(connection_url)
            self._logger.info(
                "connection_network attempt_id=%s path=%s",
                attempt_id,
                self._network.describe(connection_url),
            )
            proxy_tls_options: dict[str, Any] = (
                {"proxy_ssl": self._network.tls_context}
                if proxy is not None and urlsplit(proxy).scheme == "https"
                else {}
            )
            offered_subprotocols = (
                *((CODEX_BOUNDED_CONTRACT_SUBPROTOCOL,) if allow_bounded_content else ()),
                CODEX_CONTRACT_EVALUATION_SUBPROTOCOL,
                *((CODEX_BOUNDED_CONTENT_SUBPROTOCOL,) if allow_bounded_content else ()),
                CODEX_HISTORY_WINDOW_SUBPROTOCOL,
                CODEX_LEASE_CONTINUITY_SUBPROTOCOL,
            )
            async with connect(
                connection_url,
                additional_headers=headers,
                max_size=self._settings.agent.max_control_message_bytes,
                ping_interval=self._settings.agent.heartbeat_seconds,
                ping_timeout=self._settings.agent.ping_timeout_seconds,
                open_timeout=self._settings.agent.connection_attempt_timeout_seconds,
                close_timeout=self._settings.agent.close_timeout_seconds,
                subprotocols=[Subprotocol(value) for value in offered_subprotocols],
                proxy=proxy,
                ssl=self._network.tls_context if connection_url.startswith("wss:") else None,
                **proxy_tls_options,
            ) as connection:
                bounded_content = connection.subprotocol in {
                    CODEX_BOUNDED_CONTENT_SUBPROTOCOL,
                    CODEX_BOUNDED_CONTRACT_SUBPROTOCOL,
                }
                contract_evaluation = connection.subprotocol in {
                    CODEX_BOUNDED_CONTRACT_SUBPROTOCOL,
                    CODEX_CONTRACT_EVALUATION_SUBPROTOCOL,
                }
                content_budgets = self._settings.agent.content_budgets.model_copy(
                    update={
                        "max_receive_message_bytes": self._settings.agent.max_control_message_bytes
                    }
                )
                protocol_codec = AgentProtocolCodecRegistry(
                    bounded_content=bounded_content, contract_evaluation=contract_evaluation
                )
                continuity_negotiated = contract_evaluation or connection.subprotocol in {
                    CODEX_LEASE_CONTINUITY_SUBPROTOCOL,
                    CODEX_HISTORY_WINDOW_SUBPROTOCOL,
                    CODEX_BOUNDED_CONTENT_SUBPROTOCOL,
                }
                session = CodexDuplexConnectionSession(
                    transport=AgentWebSocketTransport(connection),
                    inbound_handler=inbound_handler,
                    policy=CodexConnectionSessionPolicy(
                        outbound_queue_capacity=self._settings.agent.writer_queue_capacity,
                        max_frame_bytes=self._settings.agent.max_control_message_bytes,
                        send_enqueue_timeout_seconds=(
                            self._settings.agent.send_enqueue_timeout_seconds
                        ),
                        send_timeout_seconds=self._settings.agent.send_timeout_seconds,
                        close_timeout_seconds=self._settings.agent.close_timeout_seconds,
                        outbound_queue_max_bytes=self._settings.agent.writer_queue_max_bytes,
                    ),
                )
                yield NegotiatedWsSession(
                    session=session,
                    bounded_content=bounded_content,
                    continuity_negotiated=continuity_negotiated,
                    content_budgets=content_budgets,
                    protocol_codec=protocol_codec,
                    connected_at=asyncio.get_running_loop().time(),
                )
        finally:
            self._handshaking = False

    def build_hello_frame(
        self,
        *,
        protocol_codec: AgentProtocolCodecRegistry,
        bounded_content: bool,
        content_budgets: AgentContentBudgets,
        handle: AppServerProcessHandle | None,
        observed_codex_version: str | None,
        evaluation: AppServerContractEvaluation,
        model_catalog: CodexModelCatalog,
        runtime_status: AgentRuntimeStatus | None,
        event_epoch: UUID,
    ) -> CodexConnectionFrame:
        """构造严格零原文脱敏的 AgentHelloV2 / AgentBoundedHelloV2 握手帧。"""

        lease_request_id = self._fence.execution_lease.begin_request()
        codex_version = handle.codex_version if handle else observed_codex_version
        app_server_schema_digest = handle.schema_digest if handle else None
        app_server_state: Literal["ready", "unavailable"] = "ready" if handle else "unavailable"
        capabilities = handle.profile.detail.capabilities if handle and handle.profile else ()
        model_ids = tuple(item.model for item in model_catalog.models)
        reasoning_efforts = tuple(
            sorted({effort for item in model_catalog.models for effort in item.reasoning_efforts})
        )
        sandbox_modes = tuple(CodexSandboxMode)
        approval_policies = tuple(CodexApprovalPolicy)
        app_server_instance_id = handle.instance_id if handle else None

        detail: AgentHelloV2Detail | AgentBoundedHelloV2Detail | AgentContractHelloV2Detail
        if bounded_content:
            detail = AgentBoundedHelloV2Detail(
                content_budgets=content_budgets,
                execution_lease_supported=True,
                lease_request_id=lease_request_id,
                agent_version=self._settings.protocol.agent_version,
                codex_version=codex_version,
                app_server_schema_digest=app_server_schema_digest,
                app_server_state=app_server_state,
                capabilities=capabilities,
                model_ids=model_ids,
                reasoning_efforts=reasoning_efforts,
                model_catalog=model_catalog,
                sandbox_modes=sandbox_modes,
                approval_policies=approval_policies,
                runtime_status=runtime_status,
                app_server_instance_id=app_server_instance_id,
                agent_event_epoch=event_epoch,
            )
        else:
            detail = AgentHelloV2Detail(
                execution_lease_supported=True,
                lease_request_id=lease_request_id,
                agent_version=self._settings.protocol.agent_version,
                codex_version=codex_version,
                app_server_schema_digest=app_server_schema_digest,
                app_server_state=app_server_state,
                capabilities=capabilities,
                model_ids=model_ids,
                reasoning_efforts=reasoning_efforts,
                model_catalog=model_catalog,
                sandbox_modes=sandbox_modes,
                approval_policies=approval_policies,
                runtime_status=runtime_status,
                app_server_instance_id=app_server_instance_id,
                agent_event_epoch=event_epoch,
            )
        if protocol_codec.contract_evaluation:
            payload = detail.model_dump(exclude={"kind"})
            detail = AgentContractHelloV2Detail(
                **payload,
                contract_evaluation=AgentContractEvaluationDetail(
                    used_contract_digest=evaluation.used_contract_digest,
                    evaluator_version=evaluation.evaluator_version,
                    evaluation_state=evaluation.state,
                    observed_codex_version=codex_version,
                    verified_capabilities=tuple(sorted(evaluation.verified_capabilities))
                    if handle
                    else (),
                    degradation_reasons=evaluation.degradation_reasons[:64],
                ),
            )
        return protocol_codec.encode_v2(
            host_id=self._settings.agent.host_id,
            key_id=self._settings.agent.key_id,
            message_id=uuid4(),
            detail=detail,
        )

    async def heartbeat_loop(
        self,
        *,
        handle: AppServerProcessHandle | None,
        sender: CodexOutboundFrameSenderPort,
        protocol_codec: AgentProtocolCodecRegistry,
        revocation_generation_getter: Callable[[], int],
    ) -> None:
        """按当前连接代次发送 V2 应用层心跳。"""

        epoch = self._fence.connection_epoch
        if epoch is None:
            raise ConnectionError("Agent心跳缺少连接代次。")
        while True:
            await asyncio.sleep(self._settings.agent.heartbeat_seconds)
            if not self._fence.accepts_connection_callback(epoch):
                raise ConnectionError("Agent心跳连接已过期。")
            await sender.send(
                protocol_codec.encode_v2(
                    host_id=self._settings.agent.host_id,
                    key_id=self._settings.agent.key_id,
                    message_id=uuid4(),
                    detail=AgentHeartbeatV2Detail(
                        lease_request_id=self._fence.execution_lease.begin_request(),
                        connection_epoch=epoch,
                        app_server_instance_id=(
                            UUID(handle.instance_id)
                            if handle and self._fence.accepts_app_server_event(handle.instance_id)
                            else None
                        ),
                        revocation_generation=revocation_generation_getter(),
                    ),
                )
            )

    async def run_reconnecting(
        self,
        *,
        attempt: Callable[[], Coroutine[Any, Any, None]],
        shutdown: asyncio.Task[None],
        critical: tuple[asyncio.Task[None], ...],
        connection_phase: Callable[[], str],
        connection_healthy: Callable[[], bool],
        on_failure: Callable[[], Awaitable[None]],
        record_state: Callable[[str, str], Awaitable[None]],
        stop_execution: Callable[[AgentExecutionStopReason], Awaitable[None]],
        exit_for_update: Callable[[], bool],
    ) -> None:
        """串行持有每次连接尝试及其退避等待，停机和监督任务在两阶段都可打断。"""

        async def interrupted(task: asyncio.Task[None] | None, timeout: float | None) -> bool:
            watched = (shutdown, *critical) if task is None else (shutdown, *critical, task)
            done, _ = await asyncio.wait(
                watched, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if shutdown in done:
                return True
            for worker in critical:
                if worker in done:
                    await worker
                    raise RuntimeError("Agent关键后台任务意外结束。")
            return False

        delay = float(self._settings.agent.reconnect_min_seconds)
        while not shutdown.done():
            self._in_backoff = False
            connection = asyncio.create_task(attempt())
            try:
                if await interrupted(connection, None):
                    return
                await connection
            except (
                OSError,
                TimeoutError,
                HTTPStatusError,
                TransportError,
                ValueError,
                InvalidHandshake,
            ) as exc:
                if shutdown.done():
                    return
                if any(task.done() for task in critical):
                    raise RuntimeError("Agent关键后台任务失败，停止运行。") from exc
                await on_failure()
                issue = AgentControlConnectionPolicy.issue(exc)
                retry = AgentControlConnectionPolicy.should_retry(exc)
                wait_seconds: float | None = None
                if retry:
                    if connection_healthy():
                        delay = float(self._settings.agent.reconnect_min_seconds)
                    await record_state("offline", issue.value)
                    wait_seconds, delay = self.compute_backoff_seconds(delay, exc)
                    self._logger.warning(
                        "Agent连接恢复：phase=%s reason=%s detail=%s retry_in=%.1fs",
                        connection_phase(),
                        issue.value,
                        AgentControlConnectionPolicy.describe(exc),
                        wait_seconds,
                    )
                else:
                    await stop_execution(
                        AgentExecutionStopReason.DEVICE_REVOKED
                        if issue == AgentConnectionIssue.AUTHORIZATION_REJECTED
                        else AgentExecutionStopReason.EXECUTION_FAILED
                    )
                    await record_state("blocked", issue.value)
                    self._logger.error(
                        "Agent连接需要修复：phase=%s reason=%s detail=%s",
                        connection_phase(),
                        issue.value,
                        AgentControlConnectionPolicy.describe(exc),
                    )
                self._in_backoff = True
                if exit_for_update() or await interrupted(None, wait_seconds):
                    return
            finally:
                self._in_backoff = False
                if not connection.done():
                    connection.cancel()
                await asyncio.gather(connection, return_exceptions=True)

    def compute_backoff_seconds(
        self,
        delay: float,
        exc: BaseException,
    ) -> tuple[float, float]:
        """计算带抖动与 Retry-After 下限的重连等待秒数及下一轮基础退避。"""

        jitter = delay * self._settings.agent.reconnect_jitter_ratio
        wait_seconds = max(
            AGENT_RETRY_MIN_WAIT_SECONDS,
            delay + _SYSTEM_RANDOM.uniform(-jitter, jitter),
            AgentControlConnectionPolicy.read_retry_after_seconds(exc) or 0,
        )
        next_delay = min(delay * 2, self._settings.agent.reconnect_max_seconds)
        return wait_seconds, next_delay

    @classmethod
    async def wait_for_session_event(
        cls,
        event: asyncio.Event,
        session_task: asyncio.Task[Any],
        *,
        timeout_seconds: float = DEFAULT_HANDSHAKE_WAIT_TIMEOUT_SECONDS,
        phase: str = "handshake",
    ) -> None:
        """握手/许可等待共享会话退出检测，且立刻感知已提前结束的会话。"""

        wait_task = asyncio.create_task(event.wait())
        try:
            done, _ = await asyncio.wait(
                (session_task, wait_task),
                timeout=timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if session_task in done:
                await cls.require_active_session(session_task)
            if wait_task not in done:
                raise TimeoutError(f"等待控制面{phase}超时。")
            await wait_task
        finally:
            if not wait_task.done():
                wait_task.cancel()
            await asyncio.gather(wait_task, return_exceptions=True)

    @staticmethod
    async def require_active_session(
        session_task: asyncio.Task[Any],
    ) -> None:
        """拒绝向已经提前结束的控制面连接继续发送。"""

        if not session_task.done():
            return
        ended = await session_task
        if isinstance(ended, CodexConnectionEnd):
            raise ended.as_exception()
        raise CodexConnectionTransportClosed("控制面WebSocket连接在握手完成前已关闭。")

    @staticmethod
    def raise_if_connection_closed_unexpectedly(shutdown_event: asyncio.Event) -> None:
        """把非停机导致的正常关闭转换为可退避重试的连接异常。"""

        if shutdown_event.is_set():
            return
        raise CodexConnectionTransportClosed("控制面WebSocket连接意外关闭，Agent将按退避策略重连。")
