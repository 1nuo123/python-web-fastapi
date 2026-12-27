"""Agent 实时事件批处理、重放缓冲、游标对账轮换与时间线落盘管线。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Final, Literal, cast
from uuid import UUID, uuid4

from src.core.codex_contract.agent_content_contract import AgentContentBudgets
from src.core.codex_contract.agent_diagnostic_contract import (
    AgentDiagnosticCode,
    AgentDiagnosticEnvelope,
    AgentDiagnosticHeader,
    AgentProtocolWarningDiagnosticDetail,
)
from src.core.codex_contract.agent_protocol_v2_contract import (
    AgentApprovalOpenedEventDetail,
    AgentDiffChangedEventDetail,
    AgentEventAckV2Detail,
    AgentEventBatchV2Detail,
    AgentEventDetail,
    AgentEventRecord,
    AgentGapEventDetail,
    AgentItemChangedEventDetail,
    AgentItemDeltaEventDetail,
    AgentPlanChangedEventDetail,
    AgentProtocolWarningEventDetail,
    AgentReplayRequestV2Detail,
    AgentThreadChangedEventDetail,
    AgentThreadMetadataChangedEventDetail,
    AgentTurnChangedEventDetail,
)
from src.core.codex_contract.app_server_product_contract import (
    AppServerDiffChangedDetail,
    AppServerItemChangedDetail,
    AppServerItemDeltaDetail,
    AppServerNoticeItem,
    AppServerPlanChangedDetail,
    AppServerProductNotificationDetail,
    AppServerThreadChangedDetail,
    AppServerThreadMetadataChangedDetail,
    AppServerThreadReadProductResult,
    AppServerTurnChangedDetail,
    AppServerWarningDetail,
)
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerNotificationName,
)
from src.core.codex_contract.connection_session_contract import (
    CodexConnectionFrame,
    CodexConnectionFrameTooLargeError,
    CodexOutboundFrameSenderPort,
)
from src.infrastructure.codex.agent_protocol_codec import AgentProtocolCodecRegistry
from src.infrastructure.codex_agent.agent_app_server_coordinator import AgentGenerationFence
from src.infrastructure.codex_agent.agent_command_journal import AgentCommandJournal
from src.infrastructure.codex_agent.agent_configuration import CodexHostAgentSettings
from src.infrastructure.codex_agent.agent_event_batcher import AgentEventBatcher
from src.infrastructure.codex_agent.agent_event_replay_buffer import (
    AgentBufferedEvent,
    AgentEventReplayBuffer,
)
from src.infrastructure.codex_agent.agent_timeline_store import AgentTimelineStore
from src.infrastructure.codex_agent.app_server_jsonrpc_client import AppServerProtocolWarning
from src.infrastructure.codex_agent.app_server_process_supervisor import AppServerProcessHandle

AGENT_PROTOCOL_WARNING_MAX_KEYS: Final[int] = 128


class AgentEventCursorRegressionError(ConnectionError):
    """控制面累计 ACK 丢失，当前 Agent 必须轮换事件 epoch。"""


class AgentEventPipeline:
    """统一管理 AgentEventBatcher、AgentEventReplayBuffer、游标对账轮换与 AgentTimelineStore。"""

    def __init__(
        self,
        *,
        settings: CodexHostAgentSettings,
        fence: AgentGenerationFence,
        journal: AgentCommandJournal,
        protocol_codec: AgentProtocolCodecRegistry,
        content_budgets: AgentContentBudgets,
        active_sender_getter: Callable[[], CodexOutboundFrameSenderPort | None],
        logger: logging.Logger,
        timeline_store: AgentTimelineStore | None = None,
    ) -> None:
        self._settings = settings
        self._fence = fence
        self._journal = journal
        self._protocol_codec = protocol_codec
        self._content_budgets = content_budgets
        self._active_sender_getter = active_sender_getter
        self._logger = logger
        self._timeline_store = timeline_store or AgentTimelineStore(
            settings.agent.state_database.with_name("timeline.sqlite3")
        )
        self._event_epoch, self._event_ack = self._journal.read_event_ack()
        self._last_event_seq = 0
        self._event_buffer = AgentEventReplayBuffer(capacity=settings.agent.max_buffered_events)
        self._event_batcher = self._build_event_batcher()
        self._batch_flush_task: asyncio.Task[None] | None = None
        self._protocol_warning_counts: dict[tuple[str, str | None], int] = {}

    @property
    def timeline_store(self) -> AgentTimelineStore:
        return self._timeline_store

    @property
    def event_epoch(self) -> UUID:
        return self._event_epoch

    @property
    def event_ack(self) -> int:
        return self._event_ack

    @property
    def last_event_seq(self) -> int:
        return self._last_event_seq

    def update_connection_negotiation(
        self,
        *,
        protocol_codec: AgentProtocolCodecRegistry,
        content_budgets: AgentContentBudgets,
    ) -> None:
        """在连接握手与有界预算确认后同步编码器与最大消息预算。"""

        self._protocol_codec = protocol_codec
        self._content_budgets = content_budgets

    async def reconcile_hello_ack_cursor(
        self,
        *,
        acknowledged_event_epoch: UUID | None,
        after_seq: int,
    ) -> None:
        """对账控制面 hello_ack 中的事件游标；回退时立即轮换事件 epoch。"""

        if acknowledged_event_epoch != self._event_epoch:
            return
        if after_seq < self._event_ack:
            await self.rotate_event_epoch()
            raise AgentEventCursorRegressionError(
                "控制面事件ACK游标回退，Agent已经轮换事件epoch并准备重连。"
            )
        self._journal.write_event_ack(
            epoch=self._event_epoch,
            after_seq=after_seq,
        )
        self._event_ack = after_seq
        self._event_buffer.discard_acknowledged(
            epoch=self._event_epoch,
            after_seq=after_seq,
        )

    def accept_event_ack(
        self,
        ack: AgentEventAckV2Detail,
        *,
        connection_epoch: int | None,
    ) -> None:
        """核对连接代次后推进累计事件 ACK 并释放重放缓冲。"""

        if not self._fence.accepts_connection_callback(connection_epoch):
            return
        if ack.agent_event_epoch != self._event_epoch:
            raise ValueError("控制面事件ACK epoch不匹配。")
        self._journal.write_event_ack(epoch=self._event_epoch, after_seq=ack.after_seq)
        self._event_ack = max(self._event_ack, ack.after_seq)
        self._event_buffer.discard_acknowledged(
            epoch=self._event_epoch,
            after_seq=ack.after_seq,
        )

    async def rotate_event_epoch(self) -> None:
        """在控制面丢失累计 ACK 时丢弃旧增量并启动新事件代次。"""

        await self.cancel_pending_flush()
        self._event_batcher = self._build_event_batcher()
        self._event_buffer.clear()
        self._event_epoch = self._journal.start_event_epoch()
        self._last_event_seq = 0
        self._event_ack = 0

    def capture_timeline(
        self,
        detail: AppServerProductNotificationDetail,
        *,
        source_instance_id: str,
    ) -> None:
        """核对 App Server 进程代次后写入本机权威时间线存储。"""

        if not self._fence.accepts_app_server_event(source_instance_id):
            return
        self._timeline_store.capture(detail)

    async def capture_turn_execution_notice(
        self,
        *,
        thread_id: str,
        turn_id: str,
        item: AppServerNoticeItem,
        source_instance_id: str,
    ) -> None:
        """记录本轮生效执行参数并投递已完成 notice 事件。"""

        if not self._fence.accepts_app_server_event(source_instance_id):
            return
        self._timeline_store.capture(
            AppServerTurnChangedDetail(
                thread_id=thread_id,
                turn_id=turn_id,
                status="inProgress",
            )
        )
        self._timeline_store.capture(
            AppServerItemChangedDetail(
                thread_id=thread_id,
                turn_id=turn_id,
                item=item,
                status="completed",
            )
        )
        await self.queue_v2_event(
            AgentItemChangedEventDetail(
                method=AppServerNotificationName.ITEM_COMPLETED,
                thread_id=thread_id,
                turn_id=turn_id,
                item=item,
                status="completed",
            ),
            source_instance_id=source_instance_id,
        )

    def supplement_thread_read_result(
        self,
        product_result: AppServerThreadReadProductResult,
        *,
        sanitize_result: Callable[
            [AppServerThreadReadProductResult], AppServerThreadReadProductResult
        ],
    ) -> AppServerThreadReadProductResult:
        """用本机时间线补齐或刷新 thread.read 结果并打上当前事件游标戳。"""

        if product_result.history_window is None:
            supplemented = self._timeline_store.supplement(product_result)
        else:
            supplemented = sanitize_result(
                self._timeline_store.refresh_history_window(product_result)
            )
        return supplemented.model_copy(
            update={
                "source_epoch": self._event_epoch,
                "source_seq": self._last_event_seq,
            }
        )

    async def queue_v2_event(
        self,
        detail: AgentEventDetail,
        *,
        source_instance_id: str,
        allow_closing_instance: bool = False,
    ) -> None:
        """核对进程代次后对实时事件做分片/容量保护并推入批处理器。"""

        if not self._fence.accepts_app_server_event(source_instance_id) and not (
            allow_closing_instance and self._fence.app_server_instance_id is None
        ):
            return
        instance_uuid = self._coerce_instance_uuid(source_instance_id)
        if isinstance(detail, AgentItemDeltaEventDetail):
            candidate = AgentEventRecord(
                agent_event_epoch=self._event_epoch,
                seq=self._last_event_seq + 1,
                event_id=UUID(int=0),
                app_server_instance_id=instance_uuid,
                occurred_at=datetime.now(UTC),
                detail=detail,
            )
            batch = AgentEventBatchV2Detail(
                agent_event_epoch=self._event_epoch,
                first_seq=candidate.seq,
                last_seq=candidate.seq,
                events=(candidate,),
            )
            if self._event_batch_encoded_size(batch) > self._settings.agent.event_batch_max_bytes:
                if len(detail.delta) < 2:
                    raise CodexConnectionFrameTooLargeError("事件元数据超过批次容量。")
                middle = len(detail.delta) // 2
                await self.queue_v2_event(
                    detail.model_copy(update={"delta": detail.delta[:middle]}),
                    source_instance_id=source_instance_id,
                    allow_closing_instance=allow_closing_instance,
                )
                await self.queue_v2_event(
                    detail.model_copy(update={"delta": detail.delta[middle:]}),
                    source_instance_id=source_instance_id,
                    allow_closing_instance=allow_closing_instance,
                )
                return
        else:
            candidate = AgentEventRecord(
                agent_event_epoch=self._event_epoch,
                seq=self._last_event_seq + 1,
                event_id=UUID(int=0),
                app_server_instance_id=instance_uuid,
                occurred_at=datetime.now(UTC),
                detail=detail,
            )
            candidate_batch = AgentEventBatchV2Detail(
                agent_event_epoch=self._event_epoch,
                first_seq=candidate.seq,
                last_seq=candidate.seq,
                events=(candidate,),
            )
            if (
                self._event_batch_encoded_size(candidate_batch)
                > self._content_budgets.max_receive_message_bytes
            ):
                if isinstance(detail, AgentApprovalOpenedEventDetail):
                    raise CodexConnectionFrameTooLargeError("审批超过协商消息容量。")
                detail = AgentProtocolWarningEventDetail(
                    reason_code="message_too_large",
                    method=detail.kind,
                )
        record = self._build_event_record(detail, instance_uuid=instance_uuid)
        result = self._event_batcher.push(record)
        for flushed_batch in result.flushed:
            await self._send_v2_batch(flushed_batch)
        if self._event_batcher.has_pending and (
            self._batch_flush_task is None or self._batch_flush_task.done()
        ):
            self._batch_flush_task = asyncio.create_task(self._flush_pending_batch())

    async def record_protocol_warning(
        self,
        warning: AppServerProtocolWarning | str,
        *,
        handle: AppServerProcessHandle | None,
        source_instance_id: str | None,
    ) -> None:
        """核对代次后输出不含原文的脱敏协议告警并推入事件流。"""

        if source_instance_id is None or not self._fence.accepts_app_server_event(
            source_instance_id
        ):
            return
        warning_text = str(warning)
        warning_digest = hashlib.sha256(warning_text.encode("utf-8")).hexdigest()[:16]
        reason_code = (
            warning.reason_code
            if isinstance(warning, AppServerProtocolWarning)
            else "app_server_protocol_warning"
        )
        warning_method = warning.method if isinstance(warning, AppServerProtocolWarning) else None
        warning_key = (reason_code, warning_method)
        if (
            warning_key not in self._protocol_warning_counts
            and len(self._protocol_warning_counts) >= AGENT_PROTOCOL_WARNING_MAX_KEYS
        ):
            self._protocol_warning_counts.pop(next(iter(self._protocol_warning_counts)))
        warning_count = self._protocol_warning_counts.get(warning_key, 0) + 1
        self._protocol_warning_counts[warning_key] = warning_count
        if handle is not None and (warning_count == 1 or warning_count & (warning_count - 1) == 0):
            self._logger.warning(
                AgentDiagnosticEnvelope(
                    header=AgentDiagnosticHeader(
                        detail_kind=AgentDiagnosticCode.APP_SERVER_PROTOCOL_WARNING,
                        host_id=str(self._settings.agent.host_id),
                        app_server_instance_id=source_instance_id,
                        process_id=handle.process.pid,
                        codex_version=handle.codex_version,
                        occurred_at=datetime.now(UTC),
                    ),
                    detail=AgentProtocolWarningDiagnosticDetail(
                        byte_count=len(warning_text.encode("utf-8")),
                        digest=warning_digest,
                        reason_code=reason_code,
                        method=warning_method,
                        count=warning_count,
                    ),
                ).to_log_line()
            )
        await self.queue_v2_event(
            AgentProtocolWarningEventDetail(
                reason_code=reason_code,
                method=warning_method,
                count=warning_count,
            ),
            source_instance_id=source_instance_id,
        )

    async def flush_buffer(
        self,
        sender: CodexOutboundFrameSenderPort,
        *,
        source_instance_id: str | None,
    ) -> None:
        """在连接恢复后排空未确认事件缓冲并在溢出时显式发送 gap。"""

        window = self._event_buffer.read_after(
            epoch=self._event_epoch,
            after_seq=self._event_ack,
        )
        if window.snapshot_required:
            first_available_seq = window.first_available_seq or 1
            gap_record = self._build_event_record(
                AgentGapEventDetail(first_available_seq=first_available_seq),
                instance_uuid=self._coerce_instance_uuid(source_instance_id),
            )
            await self._send_v2_batch(
                AgentEventBatchV2Detail(
                    agent_event_epoch=self._event_epoch,
                    first_seq=gap_record.seq,
                    last_seq=gap_record.seq,
                    events=(gap_record,),
                )
            )
        for buffered in window.events:
            await sender.send(buffered.frame)

    async def replay_events(
        self,
        request: AgentReplayRequestV2Detail,
        sender: CodexOutboundFrameSenderPort,
        *,
        connection_epoch: int | None,
        send_snapshot: Callable[[], Awaitable[None]],
    ) -> None:
        """核对连接代次后响应控制面显式事件重放请求。"""

        token = self._fence.capture_token()
        if not self._fence.accepts_connection_callback(connection_epoch):
            return
        if request.agent_event_epoch != self._event_epoch:
            await send_snapshot()
            return
        window = self._event_buffer.read_after(
            epoch=request.agent_event_epoch,
            after_seq=request.after_seq,
        )
        if window.snapshot_required:
            await send_snapshot()
        for buffered in window.events:
            if not self._fence.accepts_token(token):
                return
            await sender.send(buffered.frame)

    @staticmethod
    def map_product_notification(
        detail: AppServerProductNotificationDetail,
        method: str,
    ) -> AgentEventDetail:
        if isinstance(detail, AppServerThreadChangedDetail):
            return AgentThreadChangedEventDetail(
                method=cast(
                    Literal[
                        AppServerNotificationName.THREAD_STARTED,
                        AppServerNotificationName.THREAD_STATUS_CHANGED,
                    ],
                    AppServerNotificationName(method),
                ),
                thread=detail.thread,
            )
        if isinstance(detail, AppServerThreadMetadataChangedDetail):
            return AgentThreadMetadataChangedEventDetail(
                method=cast(
                    Literal[
                        AppServerNotificationName.THREAD_NAME_UPDATED,
                        AppServerNotificationName.THREAD_ARCHIVED,
                        AppServerNotificationName.THREAD_UNARCHIVED,
                        AppServerNotificationName.THREAD_SETTINGS_UPDATED,
                    ],
                    AppServerNotificationName(method),
                ),
                thread_id=detail.thread_id,
                display_name=detail.display_name,
                archived=detail.archived,
                execution_settings=detail.execution_settings,
            )
        if isinstance(detail, AppServerTurnChangedDetail):
            return AgentTurnChangedEventDetail(
                method=cast(
                    Literal[
                        AppServerNotificationName.TURN_STARTED,
                        AppServerNotificationName.TURN_COMPLETED,
                    ],
                    AppServerNotificationName(method),
                ),
                thread_id=detail.thread_id,
                turn_id=detail.turn_id,
                status=detail.status,
            )
        if isinstance(detail, AppServerItemChangedDetail):
            return AgentItemChangedEventDetail(
                method=cast(
                    Literal[
                        AppServerNotificationName.ITEM_STARTED,
                        AppServerNotificationName.ITEM_COMPLETED,
                        AppServerNotificationName.FILE_PATCH_UPDATED,
                    ],
                    AppServerNotificationName(method),
                ),
                thread_id=detail.thread_id,
                turn_id=detail.turn_id,
                status=detail.status,
                item=detail.item,
            )
        if isinstance(detail, AppServerItemDeltaDetail):
            return AgentItemDeltaEventDetail(
                method=cast(
                    Literal[
                        AppServerNotificationName.AGENT_MESSAGE_DELTA,
                        AppServerNotificationName.COMMAND_OUTPUT_DELTA,
                        AppServerNotificationName.FILE_OUTPUT_DELTA,
                    ],
                    AppServerNotificationName(method),
                ),
                thread_id=detail.thread_id,
                turn_id=detail.turn_id,
                item_id=detail.item_id,
                delta=detail.delta,
            )
        if isinstance(detail, AppServerPlanChangedDetail):
            return AgentPlanChangedEventDetail(
                thread_id=detail.thread_id,
                turn_id=detail.turn_id,
                explanation=detail.explanation,
                steps=detail.steps,
            )
        if isinstance(detail, AppServerDiffChangedDetail):
            return AgentDiffChangedEventDetail(
                thread_id=detail.thread_id,
                turn_id=detail.turn_id,
                unified_diff=detail.unified_diff,
                truncated=detail.truncated,
            )
        if isinstance(detail, AppServerWarningDetail):
            return AgentProtocolWarningEventDetail(
                reason_code=detail.reason_code,
                method=method,
            )
        raise ValueError("App Server产品通知未映射到Agent事件。")

    async def cancel_pending_flush(self) -> None:
        flush_task = self._batch_flush_task
        self._batch_flush_task = None
        if flush_task is not None and not flush_task.done():
            flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)

    def close(self) -> None:
        self._timeline_store.close()

    async def _flush_pending_batch(self) -> None:
        await asyncio.sleep(self._settings.agent.event_batch_window_milliseconds / 1_000)
        if self._event_batcher.has_pending:
            await self._send_v2_batch(self._event_batcher.flush())

    def _build_event_batcher(self) -> AgentEventBatcher:
        return AgentEventBatcher(
            window=timedelta(milliseconds=self._settings.agent.event_batch_window_milliseconds),
            max_bytes=self._settings.agent.event_batch_max_bytes,
            encoded_size=self._event_batch_encoded_size,
        )

    def _event_batch_encoded_size(self, batch: AgentEventBatchV2Detail) -> int:
        return len(
            self._protocol_codec.encode_v2(
                host_id=self._settings.agent.host_id,
                key_id=self._settings.agent.key_id,
                message_id=UUID(int=0),
                detail=batch,
            )
            .model_dump_json()
            .encode("utf-8")
        )

    async def _send_v2_batch(self, batch: AgentEventBatchV2Detail) -> None:
        frame = self._protocol_codec.encode_v2(
            host_id=self._settings.agent.host_id,
            key_id=self._settings.agent.key_id,
            message_id=uuid4(),
            detail=batch,
        )
        await self._send_or_buffer(
            frame,
            seq=batch.last_seq,
            retain_until_ack=True,
        )

    async def _send_or_buffer(
        self,
        frame: CodexConnectionFrame,
        *,
        seq: int | None = None,
        retain_until_ack: bool = False,
    ) -> None:
        buffered = AgentBufferedEvent(
            epoch=self._event_epoch,
            seq=seq if seq is not None else self._journal.next_event_seq(),
            frame=frame,
        )
        self._event_buffer.append(buffered)
        sender = self._active_sender_getter()
        if sender is not None:
            try:
                await sender.send(frame)
                if not retain_until_ack:
                    self._event_buffer.discard_acknowledged(
                        epoch=buffered.epoch,
                        after_seq=buffered.seq,
                    )
            except (ConnectionError, RuntimeError, TimeoutError):
                pass

    def _build_event_record(
        self,
        detail: AgentEventDetail,
        *,
        instance_uuid: UUID,
    ) -> AgentEventRecord:
        self._last_event_seq = self._journal.next_event_seq()
        return AgentEventRecord(
            agent_event_epoch=self._event_epoch,
            seq=self._last_event_seq,
            event_id=uuid4(),
            app_server_instance_id=instance_uuid,
            occurred_at=datetime.now(UTC),
            detail=detail,
        )

    @staticmethod
    def _coerce_instance_uuid(instance_id: str | None) -> UUID:
        if not instance_id:
            return UUID(int=0)
        try:
            return UUID(instance_id)
        except ValueError:
            return UUID(bytes=hashlib.sha256(instance_id.encode("utf-8")).digest()[:16])
