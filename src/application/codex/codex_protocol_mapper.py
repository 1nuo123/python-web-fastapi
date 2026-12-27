"""Codex App Server 事件到稳定浏览器产品事件的转换。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast
from uuid import UUID

from pydantic import JsonValue

from src.core.codex_contract.agent_protocol_contract import CodexAgentRealtimeEvent
from src.core.codex_contract.agent_protocol_v2_contract import (
    AgentApprovalOpenedEventDetail,
    AgentDiffChangedEventDetail,
    AgentGapEventDetail,
    AgentItemChangedEventDetail,
    AgentItemDeltaEventDetail,
    AgentPlanChangedEventDetail,
    AgentProtocolWarningEventDetail,
    AgentThreadChangedEventDetail,
    AgentThreadMetadataChangedEventDetail,
    AgentTurnChangedEventDetail,
)
from src.core.codex_contract.app_server_jsonrpc_contract import AppServerErrorKind
from src.core.codex_contract.app_server_product_contract import (
    AppServerAgentMessageItem,
    AppServerCommandItem,
    AppServerContextCompactionItem,
    AppServerDiffItem,
    AppServerFileChange,
    AppServerNoticeItem,
    AppServerPlanItem,
    AppServerProductTimelineItem,
    AppServerThreadReadProductResult,
    AppServerUserMessageItem,
    parse_app_server_client_operation_id,
)
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerNotificationName,
)
from src.core.codex_contract.app_server_used_contract import is_app_server_turn_terminal
from src.core.codex_contract.realtime_event_contract import CodexRealtimeEventType
from src.core.codex_contract.thread_contract import (
    CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
    CodexDiffChangeKind,
    CodexDiffFileSnapshot,
    CodexDiffHunkSnapshot,
    CodexDiffLineKind,
    CodexDiffLineSnapshot,
    CodexDiffSnapshot,
    CodexPlanStepSnapshot,
    CodexPlanStepStatus,
    CodexTimelineItemEnvelope,
)
from src.domain.codex.thread_title_policy import CodexThreadTitlePolicy

MAX_PRODUCT_TEXT_CHARS = 1_048_576
MAX_PRODUCT_DELTA_CHARS = 64 * 1024
MAX_PRODUCT_DIFF_FILES = 200
MAX_PRODUCT_DIFF_LINES_PER_FILE = 5_000
MAX_PRODUCT_DIFF_LINE_CHARS = 4_096
DIFF_HUNK_HEADER_PATTERN = re.compile(
    r"^@@\s+-(?P<old_start>\d+)(?:,(?P<old_count>\d+))?"
    r"\s+\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))?\s+@@"
)
HIDDEN_DIFF_PATH = "[路径已隐藏]"
APP_SERVER_THREAD_READ_PRODUCT_FIELD = "productThreadRead"


@dataclass(frozen=True, slots=True)
class CodexProductEvent:
    """尚未绑定浏览器连接 epoch/seq 的产品事件。"""

    host_id: UUID
    workspace_id: UUID | None
    thread_id: str | None
    turn_id: str | None
    item_id: str | None
    event_type: CodexRealtimeEventType
    payload: dict[str, JsonValue]
    occurred_at: datetime | None = None
    source_epoch: UUID | None = None
    source_seq: int | None = None


@dataclass(frozen=True, slots=True)
class CodexMappedThreadSnapshot:
    """App Server thread/read 转换后的内部强类型结果。"""

    thread: dict[str, JsonValue]
    turns: list[dict[str, JsonValue]]
    items: list[CodexTimelineItemEnvelope]
    source_epoch: UUID | None = None
    source_seq: int = 0


class CodexProtocolMapper:
    """集中隔离 App Server 字段和版本差异，前端不接触 method/params。"""

    def map_event(
        self,
        event: CodexAgentRealtimeEvent,
        *,
        workspace_id: UUID | None,
    ) -> CodexProductEvent | None:
        if event.detail is not None:
            return self._map_typed_event(event, workspace_id=workspace_id)
        if workspace_id is None and event.method in {"thread/started", "thread/status/changed"}:
            return None
        params = self._mapping(event.params)
        if params is None:
            return self._warning(event, "App Server事件参数不是对象。")
        method = event.method
        if method == "internal/event.gap":
            return self._event(
                event,
                workspace_id,
                None,
                None,
                None,
                CodexRealtimeEventType.STREAM_GAP_DETECTED,
                {"reason": "agent_buffer_overflow"},
            )
        if method == "internal/protocol.warning":
            warning = params.get("warning")
            return self._warning(event, str(warning or "Agent协议告警。"))
        thread_id = self._string(params, "threadId")
        turn_id = self._string(params, "turnId")
        item_id = self._string(params, "itemId")
        if method == "thread/started":
            thread = self._mapping(params.get("thread"))
            if thread is None:
                return self._warning(event, "thread/started缺少thread。")
            thread_id = self._string(thread, "id")
            return self._event(
                event,
                workspace_id,
                thread_id,
                None,
                None,
                CodexRealtimeEventType.THREAD_UPDATED,
                {"thread": self.to_thread(thread, event.host_id, workspace_id)},
            )
        if method == "thread/status/changed":
            if thread_id is None:
                return self._warning(event, "thread/status/changed缺少threadId。")
            return self._event(
                event,
                workspace_id,
                thread_id,
                None,
                None,
                CodexRealtimeEventType.THREAD_UPDATED,
                {
                    "thread": {
                        "host_id": str(event.host_id),
                        "workspace_id": str(workspace_id),
                        "upstream_thread_id": thread_id,
                        "status": self._status(params.get("status")),
                    }
                },
            )
        if method in {"turn/started", "turn/completed"}:
            turn = self._mapping(params.get("turn"))
            if turn is None or thread_id is None:
                return self._warning(event, f"{method}缺少thread或turn。")
            turn_payload = self.to_turn(turn, thread_id)
            turn_id = cast(str, turn_payload["turn_id"])
            event_type = self._turn_event_type(method, cast(str, turn_payload["status"]))
            if event_type == CodexRealtimeEventType.PROTOCOL_WARNING:
                return self._warning(event, "上游回合状态待核对。")
            return self._event(
                event,
                workspace_id,
                thread_id,
                turn_id,
                None,
                event_type,
                {"turn": turn_payload},
            )
        if method in {"item/started", "item/completed"}:
            item = self._mapping(params.get("item"))
            if item is None or thread_id is None:
                return self._warning(event, f"{method}缺少item或threadId。")
            mapped_item = self.to_item(
                item,
                thread_id=thread_id,
                turn_id=turn_id,
                completed=method == "item/completed",
            )
            if mapped_item is None:
                return None
            item_id = mapped_item.header.item_id
            return self._event(
                event,
                workspace_id,
                thread_id,
                turn_id,
                item_id,
                CodexRealtimeEventType.ITEM_UPSERT,
                {"item": mapped_item.model_dump(mode="json")},
            )
        if method in {
            "item/agentMessage/delta",
            "item/plan/delta",
            "item/reasoning/summaryTextDelta",
            "item/reasoning/textDelta",
            "item/commandExecution/outputDelta",
            "item/fileChange/outputDelta",
        }:
            delta = params.get("delta")
            if not all(isinstance(value, str) for value in (thread_id, item_id, delta)):
                return self._warning(event, f"{method}缺少delta定位字段。")
            return self._event(
                event,
                workspace_id,
                thread_id,
                turn_id,
                item_id,
                CodexRealtimeEventType.ITEM_DELTA,
                {
                    "item_id": item_id,
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "delta": self._bounded(cast(str, delta), MAX_PRODUCT_DELTA_CHARS),
                },
            )
        if method == "turn/plan/updated":
            plan = params.get("plan")
            if thread_id is None or turn_id is None or not isinstance(plan, list):
                return self._warning(event, "turn/plan/updated缺少定位字段。")
            return self._event(
                event,
                workspace_id,
                thread_id,
                turn_id,
                f"plan-{turn_id}",
                CodexRealtimeEventType.TURN_PLAN_UPDATED,
                {
                    "item_id": f"plan-{turn_id}",
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "explanation": params.get("explanation"),
                    "steps": [item.model_dump(mode="json") for item in self._map_plan_steps(plan)],
                },
            )
        if method == "turn/diff/updated":
            diff = params.get("diff")
            if thread_id is None or turn_id is None or not isinstance(diff, str):
                return self._warning(event, "turn/diff/updated缺少定位字段。")
            return self._event(
                event,
                workspace_id,
                thread_id,
                turn_id,
                f"diff-{turn_id}",
                CodexRealtimeEventType.TURN_DIFF_UPDATED,
                {
                    "item_id": f"diff-{turn_id}",
                    "thread_id": thread_id,
                    "turn_id": turn_id,
                    "diff": self._parse_diff(diff).model_dump(mode="json"),
                },
            )
        if method in {"warning", "guardianWarning", "configWarning", "deprecationNotice"}:
            message = params.get("message") or params.get("warning") or method
            return self._warning(event, str(message))
        if method == "error":
            message = params.get("message") or "Codex App Server报告错误。"
            return self._warning(event, str(message))
        return None

    def _map_typed_event(
        self,
        event: CodexAgentRealtimeEvent,
        *,
        workspace_id: UUID | None,
    ) -> CodexProductEvent | None:
        """直接消费 v2 判别联合，避免回退到有损字典协议。"""

        detail = event.detail
        # Thread notifications can precede the creation result. The result and
        # index snapshot supply the workspace identity required by thread.updated.
        if workspace_id is None and isinstance(
            detail, (AgentThreadChangedEventDetail, AgentThreadMetadataChangedEventDetail)
        ):
            return None
        if isinstance(detail, AgentGapEventDetail):
            return self._event(
                event,
                workspace_id,
                None,
                None,
                None,
                CodexRealtimeEventType.STREAM_GAP_DETECTED,
                {"reason": "agent_event_buffer_overflow"},
            )
        if isinstance(detail, AgentProtocolWarningEventDetail):
            try:
                message = AppServerErrorKind(detail.reason_code).description
            except ValueError:
                message = f"Agent协议告警：{detail.reason_code}"
            return self._warning(event, message)
        if isinstance(detail, AgentThreadChangedEventDetail):
            thread = detail.thread
            return self._event(
                event,
                workspace_id,
                thread.thread_id,
                None,
                None,
                CodexRealtimeEventType.THREAD_UPDATED,
                {
                    "thread": {
                        "host_id": str(event.host_id),
                        "workspace_id": str(workspace_id),
                        "upstream_thread_id": thread.thread_id,
                        **self._thread_title_fields(thread.display_name),
                        "model": thread.model_id,
                        "model_provider": thread.model_provider,
                        "status": self._thread_status(thread.status),
                        **({"archived": thread.archived} if thread.archived is not None else {}),
                        "created_at": self._iso_epoch(thread.created_at),
                        "recency_at": self._iso_epoch(
                            thread.recency_at
                            if thread.recency_at is not None
                            else thread.updated_at
                        ),
                        "updated_at": self._iso_epoch(thread.updated_at),
                    }
                },
            )
        if isinstance(detail, AgentThreadMetadataChangedEventDetail):
            return self._event(
                event,
                workspace_id,
                detail.thread_id,
                None,
                None,
                CodexRealtimeEventType.THREAD_UPDATED,
                {
                    "thread": {
                        "host_id": str(event.host_id),
                        "workspace_id": str(workspace_id),
                        "upstream_thread_id": detail.thread_id,
                        **self._thread_title_fields(detail.display_name),
                        "archived": detail.archived,
                        **(
                            detail.execution_settings.model_dump(mode="json")
                            if detail.execution_settings is not None
                            else {}
                        ),
                    }
                },
            )
        if isinstance(detail, AgentTurnChangedEventDetail):
            event_type = self._turn_event_type(detail.method.value, detail.status)
            if event_type == CodexRealtimeEventType.PROTOCOL_WARNING:
                return self._warning(event, "上游回合状态待核对。")
            return self._event(
                event,
                workspace_id,
                detail.thread_id,
                detail.turn_id,
                None,
                event_type,
                {
                    "turn": {
                        "turn_id": detail.turn_id,
                        "thread_id": detail.thread_id,
                        "status": detail.status,
                        "started_at": event.occurred_at.isoformat()
                        if detail.method is AppServerNotificationName.TURN_STARTED
                        else None,
                        "completed_at": event.occurred_at.isoformat()
                        if detail.method is AppServerNotificationName.TURN_COMPLETED
                        else None,
                        "error_message": None,
                    }
                },
            )
        if isinstance(detail, AgentItemChangedEventDetail):
            item = self._to_product_timeline_item(
                detail.item,
                thread_id=detail.thread_id,
                turn_id=detail.turn_id,
                completed=detail.status == "completed",
            )
            return self._event(
                event,
                workspace_id,
                detail.thread_id,
                detail.turn_id,
                detail.item.item_id,
                CodexRealtimeEventType.ITEM_UPSERT,
                {"item": item.model_dump(mode="json")},
            )
        if isinstance(detail, AgentItemDeltaEventDetail):
            return self._event(
                event,
                workspace_id,
                detail.thread_id,
                detail.turn_id,
                detail.item_id,
                CodexRealtimeEventType.ITEM_DELTA,
                {
                    "item_id": detail.item_id,
                    "thread_id": detail.thread_id,
                    "turn_id": detail.turn_id,
                    "delta": detail.delta,
                },
            )
        if isinstance(detail, AgentPlanChangedEventDetail):
            return self._event(
                event,
                workspace_id,
                detail.thread_id,
                detail.turn_id,
                f"plan-{detail.turn_id}",
                CodexRealtimeEventType.TURN_PLAN_UPDATED,
                {
                    "item_id": f"plan-{detail.turn_id}",
                    "thread_id": detail.thread_id,
                    "turn_id": detail.turn_id,
                    "explanation": detail.explanation or "",
                    "steps": [step.model_dump(mode="json") for step in detail.steps],
                },
            )
        if isinstance(detail, AgentDiffChangedEventDetail):
            return self._event(
                event,
                workspace_id,
                detail.thread_id,
                detail.turn_id,
                f"diff-{detail.turn_id}",
                CodexRealtimeEventType.TURN_DIFF_UPDATED,
                {
                    "item_id": f"diff-{detail.turn_id}",
                    "thread_id": detail.thread_id,
                    "turn_id": detail.turn_id,
                    "diff": self._parse_diff(detail.unified_diff).model_dump(mode="json"),
                },
            )
        if isinstance(detail, AgentApprovalOpenedEventDetail):
            return None
        return None

    def _to_product_timeline_item(
        self,
        item: AppServerProductTimelineItem,
        *,
        thread_id: str,
        turn_id: str | None,
        completed: bool,
    ) -> CodexTimelineItemEnvelope:
        """把 Agent 强类型产品条目映射为浏览器时间线判别联合。"""

        item_status = self._timeline_item_status(item, completed=completed)
        header: dict[str, JsonValue] = {
            "item_id": item.item_id,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
            "status": item_status,
        }
        if isinstance(item, AppServerUserMessageItem):
            payload: dict[str, JsonValue] = {
                "kind": "user_message",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "text": item.text,
            }
            header["client_operation_id"] = (
                str(item.client_operation_id) if item.client_operation_id is not None else None
            )
        elif isinstance(item, AppServerAgentMessageItem):
            payload = {
                "kind": "agent_message",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "text": item.text,
            }
        elif isinstance(item, AppServerNoticeItem):
            payload = {
                "kind": "notice",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "label": "推理摘要" if item.label == "reasoning" else item.label,
                "text": item.text,
            }
        elif isinstance(item, AppServerContextCompactionItem):
            payload = {
                "kind": "context_compaction",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "label": "上下文已压缩",
            }
        elif isinstance(item, AppServerPlanItem):
            payload = {
                "kind": "plan",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "explanation": item.explanation,
                "steps": [step.model_dump(mode="json") for step in item.steps],
            }
        elif isinstance(item, AppServerCommandItem):
            payload = {
                "kind": "command",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "command": item.command,
                "output": item.output,
                "exit_code": item.exit_code,
            }
        elif isinstance(item, AppServerDiffItem):
            payload = {
                "kind": "diff",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "diff": self._structured_diff(item.changes, item.unified_diff).model_dump(
                    mode="json"
                ),
            }
        if item.content is not None:
            payload["content"] = item.content.model_dump(mode="json")
        header["detail_kind"] = cast(str, payload["kind"])
        return CodexTimelineItemEnvelope.model_validate({"header": header, "detail": payload})

    def _timeline_item_status(
        self,
        item: AppServerProductTimelineItem,
        *,
        completed: bool,
    ) -> str:
        """保留官方 item 终态，避免历史条目无条件标记 completed。"""

        if isinstance(item, (AppServerCommandItem, AppServerDiffItem)):
            if item.status in {"failed", "declined"}:
                return "failed"
            if item.status == "inProgress":
                return "streaming"
        return "completed" if completed else "streaming"

    def _structured_diff(
        self,
        changes: tuple[AppServerFileChange, ...],
        unified_diff: str,
    ) -> CodexDiffSnapshot:
        """优先使用上游结构化 path/kind，正文存在时复用其 hunk。"""

        if not changes:
            return self._parse_diff(unified_diff)
        files: list[CodexDiffFileSnapshot] = []
        for change in changes[:MAX_PRODUCT_DIFF_FILES]:
            parsed = self._parse_diff(change.diff) if change.diff else None
            parsed_file = parsed.files[0] if parsed is not None and parsed.files else None
            has_parsed_hunks = parsed_file is not None and bool(parsed_file.hunks)
            try:
                change_kind = CodexDiffChangeKind(change.change_kind)
            except ValueError:
                continue
            files.append(
                CodexDiffFileSnapshot(
                    path=self._sanitize_diff_path(change.path),
                    old_path=(
                        self._sanitize_diff_path(change.old_path)
                        if change.old_path is not None
                        else (parsed_file.old_path if parsed_file is not None else None)
                    ),
                    change_kind=change_kind,
                    binary=(
                        parsed_file.binary
                        if has_parsed_hunks and parsed_file is not None
                        else False
                    ),
                    large=(
                        parsed_file.large if has_parsed_hunks and parsed_file is not None else False
                    ),
                    truncated=(
                        parsed_file.truncated
                        if has_parsed_hunks and parsed_file is not None
                        else len(change.diff.splitlines()) > MAX_PRODUCT_DIFF_LINES_PER_FILE
                    ),
                    hunks=(
                        parsed_file.hunks
                        if has_parsed_hunks and parsed_file is not None
                        else self._raw_added_content_hunks(change)
                    ),
                )
            )
        return CodexDiffSnapshot(
            files=tuple(files),
            total_characters=sum(len(change.diff) for change in changes),
            truncated=(
                len(changes) > MAX_PRODUCT_DIFF_FILES or any(file.truncated for file in files)
            ),
        )

    def _raw_added_content_hunks(
        self,
        change: AppServerFileChange,
    ) -> tuple[CodexDiffHunkSnapshot, ...]:
        """将新增文件的非 unified-diff 正文变成可审阅的新增 hunk。"""

        if change.change_kind != "added" or not change.diff:
            return ()
        lines = change.diff.splitlines()
        if not lines:
            return ()
        limited_lines = lines[:MAX_PRODUCT_DIFF_LINES_PER_FILE]
        return (
            CodexDiffHunkSnapshot(
                header=f"@@ -0,0 +1,{len(lines)} @@",
                old_start=0,
                new_start=1,
                lines=tuple(
                    CodexDiffLineSnapshot(
                        kind=CodexDiffLineKind.ADDITION,
                        content=line[:MAX_PRODUCT_DIFF_LINE_CHARS],
                        new_line_number=index,
                    )
                    for index, line in enumerate(limited_lines, start=1)
                ),
            ),
        )

    @staticmethod
    def _thread_title_fields(value: JsonValue | None) -> dict[str, JsonValue]:
        """复用标题策略；上游空标题表示缺省，不覆盖已有权威标题及来源。"""

        title = CodexThreadTitlePolicy().normalize(value if isinstance(value, str) else None)
        return {"display_name": title, "title_source": "app_server"} if title else {}

    def to_thread(
        self,
        thread: Mapping[str, JsonValue],
        host_id: UUID,
        workspace_id: UUID | None,
    ) -> dict[str, JsonValue]:
        thread_id = self._string(thread, "id") or "unknown"
        return {
            "host_id": str(host_id),
            "workspace_id": str(workspace_id) if workspace_id else "",
            "upstream_thread_id": thread_id,
            **self._thread_title_fields(thread.get("name")),
            "model": None,
            "model_provider": thread.get("modelProvider"),
            "status": self._thread_status(thread.get("status")),
            "active_turn_id": self._active_turn_id(thread),
            "archived": False,
            "created_at": self._iso_epoch(thread.get("createdAt")),
            "recency_at": self._iso_epoch(
                thread.get("recencyAt")
                if thread.get("recencyAt") is not None
                else thread.get("updatedAt")
            ),
            "updated_at": self._iso_epoch(thread.get("updatedAt")),
        }

    def to_turn(
        self,
        turn: Mapping[str, JsonValue],
        thread_id: str,
    ) -> dict[str, JsonValue]:
        return {
            "turn_id": self._string(turn, "id") or "unknown",
            "thread_id": thread_id,
            "status": self._status(turn.get("status")),
            "started_at": self._iso_epoch(turn.get("startedAt")),
            "completed_at": self._iso_epoch(turn.get("completedAt")),
            "error_message": self._error_message(turn.get("error")),
        }

    def to_item(
        self,
        item: Mapping[str, JsonValue],
        *,
        thread_id: str,
        turn_id: str | None,
        completed: bool,
    ) -> CodexTimelineItemEnvelope | None:
        item_id = self._string(item, "id")
        item_type = self._string(item, "type")
        if item_id is None or item_type is None:
            return None
        status = self._legacy_item_status(item, completed=completed)
        header: dict[str, JsonValue] = {
            "item_id": item_id,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
            "status": status,
        }
        if item_type == "userMessage":
            client_operation_id = parse_app_server_client_operation_id(item.get("clientId"))
            header["client_operation_id"] = (
                str(client_operation_id) if client_operation_id is not None else None
            )
            detail: dict[str, JsonValue] = {
                "kind": "user_message",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "text": self._bounded(
                    self._user_message_text(item.get("content")), MAX_PRODUCT_TEXT_CHARS
                ),
            }
        elif item_type == "agentMessage":
            detail = {
                "kind": "agent_message",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "text": self._bounded(str(item.get("text") or ""), MAX_PRODUCT_TEXT_CHARS),
            }
        elif item_type == "notice":
            label = self._string(item, "label")
            if label is None:
                return None
            detail = {
                "kind": "notice",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "label": "推理摘要" if label == "reasoning" else label[:64],
                "text": self._bounded(str(item.get("text") or ""), MAX_PRODUCT_TEXT_CHARS),
            }
        elif item_type == "reasoning":
            summaries = item.get("summary")
            text = (
                "\n".join(str(value) for value in summaries) if isinstance(summaries, list) else ""
            )
            detail = {
                "kind": "notice",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "label": "推理摘要",
                "text": self._bounded(text, MAX_PRODUCT_TEXT_CHARS),
            }
        elif item_type == "contextCompaction":
            detail = {
                "kind": "context_compaction",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "label": "上下文已压缩",
            }
        elif item_type == "plan":
            detail = {
                "kind": "plan",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "explanation": self._bounded(str(item.get("text") or ""), MAX_PRODUCT_TEXT_CHARS),
                "steps": [],
            }
        elif item_type == "commandExecution":
            detail = {
                "kind": "command",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "command": self._bounded(str(item.get("command") or ""), MAX_PRODUCT_TEXT_CHARS),
                "output": self._bounded(
                    str(item.get("aggregatedOutput") or ""),
                    MAX_PRODUCT_TEXT_CHARS,
                ),
                "exit_code": item.get("exitCode"),
            }
        elif item_type == "fileChange":
            changes = item.get("changes")
            file_changes: list[AppServerFileChange] = []
            diffs: list[str] = []
            if isinstance(changes, list):
                for change in changes:
                    mapping = self._mapping(change)
                    if mapping is None:
                        continue
                    diff = mapping.get("diff")
                    if isinstance(diff, str):
                        diffs.append(diff)
                    path = mapping.get("path")
                    kind = self._mapping(mapping.get("kind"))
                    kind_type = kind.get("type") if kind is not None else None
                    move_path = kind.get("move_path") if kind is not None else None
                    change_kind = (
                        "added"
                        if kind_type == "add"
                        else "deleted"
                        if kind_type == "delete"
                        else "renamed"
                        if kind_type == "update" and isinstance(move_path, str) and move_path
                        else "modified"
                        if kind_type == "update"
                        else None
                    )
                    if isinstance(path, str) and path and change_kind is not None:
                        file_changes.append(
                            AppServerFileChange(
                                path=(
                                    move_path[:1_024]
                                    if change_kind == "renamed" and isinstance(move_path, str)
                                    else path[:1_024]
                                ),
                                change_kind=cast(
                                    Literal["added", "modified", "deleted", "renamed"],
                                    change_kind,
                                ),
                                diff=diff if isinstance(diff, str) else "",
                                old_path=(path[:1_024] if change_kind == "renamed" else None),
                            )
                        )
            detail = {
                "kind": "diff",
                "schema_version": CODEX_TIMELINE_ITEM_SCHEMA_VERSION,
                "diff": self._structured_diff(
                    tuple(file_changes),
                    "\n".join(diffs),
                ).model_dump(mode="json"),
            }
        else:
            return None
        header["detail_kind"] = cast(str, detail["kind"])
        return CodexTimelineItemEnvelope.model_validate({"header": header, "detail": detail})

    @staticmethod
    def _legacy_item_status(item: Mapping[str, JsonValue], *, completed: bool) -> str:
        """为仍走 v1 兼容输入的工具 item 保留官方终态。"""

        if item.get("type") in {"commandExecution", "fileChange"}:
            upstream_status = item.get("status")
            if upstream_status in {"failed", "declined"}:
                return "failed"
            if upstream_status == "inProgress":
                return "streaming"
        return "completed" if completed else "streaming"

    def to_thread_snapshot(
        self,
        raw: JsonValue,
        *,
        host_id: UUID,
        workspace_id: UUID,
    ) -> CodexMappedThreadSnapshot:
        response = self._mapping(raw)
        product_snapshot = (
            response.get(APP_SERVER_THREAD_READ_PRODUCT_FIELD) if response is not None else None
        )
        if isinstance(product_snapshot, Mapping):
            try:
                return self._to_product_thread_snapshot(
                    AppServerThreadReadProductResult.model_validate(product_snapshot),
                    host_id=host_id,
                    workspace_id=workspace_id,
                )
            except ValueError as exc:
                raise ValueError("thread/read产品快照不符合冻结契约。") from exc
        thread = self._mapping(response.get("thread")) if response is not None else None
        if thread is None:
            raise ValueError("thread/read响应缺少thread。")
        thread_id = self._string(thread, "id")
        if thread_id is None:
            raise ValueError("thread/read响应缺少thread.id。")
        turns_payload: list[dict[str, JsonValue]] = []
        items_payload: list[CodexTimelineItemEnvelope] = []
        turns = thread.get("turns")
        if isinstance(turns, list):
            for raw_turn in turns:
                turn = self._mapping(raw_turn)
                if turn is None:
                    continue
                mapped_turn = self.to_turn(turn, thread_id)
                turn_id = cast(str, mapped_turn["turn_id"])
                turns_payload.append(mapped_turn)
                items = turn.get("items")
                if isinstance(items, list):
                    for raw_item in items:
                        item = self._mapping(raw_item)
                        if item is None:
                            continue
                        mapped_item = self.to_item(
                            item,
                            thread_id=thread_id,
                            turn_id=turn_id,
                            completed=True,
                        )
                        if mapped_item is not None:
                            items_payload.append(mapped_item)
        return CodexMappedThreadSnapshot(
            thread=self.to_thread(thread, host_id, workspace_id),
            turns=turns_payload,
            items=items_payload,
        )

    def _to_product_thread_snapshot(
        self,
        snapshot: AppServerThreadReadProductResult,
        *,
        host_id: UUID,
        workspace_id: UUID,
    ) -> CodexMappedThreadSnapshot:
        """历史读取复用 Agent 实时事件的强类型 item 归一化。"""

        thread = self.to_thread(
            {
                "id": snapshot.thread.thread_id,
                "name": snapshot.thread.display_name,
                "modelProvider": snapshot.thread.model_provider,
                "status": snapshot.thread.status,
                "createdAt": snapshot.thread.created_at,
                "updatedAt": snapshot.thread.updated_at,
                "recencyAt": snapshot.thread.recency_at,
            },
            host_id,
            workspace_id,
        )
        turns: list[dict[str, JsonValue]] = []
        items: list[CodexTimelineItemEnvelope] = []
        for turn in snapshot.turns:
            turns.append(
                {
                    "turn_id": turn.turn_id,
                    "thread_id": snapshot.thread.thread_id,
                    "items_complete": turn.items_complete,
                    "status": turn.status,
                    "started_at": self._iso_epoch(turn.started_at),
                    "completed_at": self._iso_epoch(turn.completed_at),
                    "error_message": turn.error_message,
                }
            )
            items.extend(
                self._to_product_timeline_item(
                    item,
                    thread_id=snapshot.thread.thread_id,
                    turn_id=turn.turn_id,
                    completed=is_app_server_turn_terminal(turn.status),
                )
                for item in turn.items
            )
        return CodexMappedThreadSnapshot(
            thread=thread,
            turns=turns,
            items=items,
            source_epoch=snapshot.source_epoch,
            source_seq=snapshot.source_seq,
        )

    def _event(
        self,
        source: CodexAgentRealtimeEvent,
        workspace_id: UUID | None,
        thread_id: str | None,
        turn_id: str | None,
        item_id: str | None,
        event_type: CodexRealtimeEventType,
        payload: dict[str, JsonValue],
    ) -> CodexProductEvent:
        return CodexProductEvent(
            host_id=source.host_id,
            workspace_id=workspace_id,
            thread_id=thread_id,
            turn_id=turn_id,
            item_id=item_id,
            event_type=event_type,
            payload=payload,
            occurred_at=source.occurred_at,
            source_epoch=source.source_epoch,
            source_seq=source.source_seq,
        )

    def _warning(self, source: CodexAgentRealtimeEvent, warning: str) -> CodexProductEvent:
        return self._event(
            source,
            None,
            None,
            None,
            None,
            CodexRealtimeEventType.PROTOCOL_WARNING,
            {"warning": warning[:512]},
        )

    def _turn_event_type(self, method: str, status: str) -> CodexRealtimeEventType:
        if method == "turn/started":
            return CodexRealtimeEventType.TURN_STARTED
        if not is_app_server_turn_terminal(status):
            return CodexRealtimeEventType.PROTOCOL_WARNING
        if status in {"failed", "systemError"}:
            return CodexRealtimeEventType.TURN_FAILED
        if status in {"interrupted", "cancelled"}:
            return CodexRealtimeEventType.TURN_INTERRUPTED
        return CodexRealtimeEventType.TURN_COMPLETED

    def _mapping(self, value: object) -> Mapping[str, JsonValue] | None:
        return cast(Mapping[str, JsonValue], value) if isinstance(value, Mapping) else None

    def _string(self, mapping: Mapping[str, JsonValue], key: str) -> str | None:
        value = mapping.get(key)
        return value if isinstance(value, str) and value else None

    def _status(self, value: JsonValue | None) -> str:
        if isinstance(value, str):
            return value
        mapping = self._mapping(value)
        if mapping is not None:
            status_type = mapping.get("type")
            if isinstance(status_type, str):
                return "failed" if status_type == "systemError" else status_type
        return "unknown"

    def _thread_status(self, value: JsonValue | None) -> str:
        """把上游运行时状态收敛为控制面会话状态。"""

        status = self._status(value)
        if status in {"active", "inProgress"}:
            return "active"
        if status in {"interrupted", "cancelled"}:
            return "interrupted"
        if status in {"failed", "systemError"}:
            return "failed"
        if status in {"idle", "completed"}:
            return "idle"
        return "unknown"

    def _active_turn_id(self, thread: Mapping[str, JsonValue]) -> str | None:
        turns = thread.get("turns")
        if not isinstance(turns, list):
            return None
        for raw_turn in reversed(turns):
            turn = self._mapping(raw_turn)
            if turn is not None and self._status(turn.get("status")) in {"active", "inProgress"}:
                return self._string(turn, "id")
        return None

    def _iso_epoch(self, value: JsonValue | None) -> str | None:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        from datetime import UTC, datetime

        return datetime.fromtimestamp(value, tz=UTC).isoformat()

    def _user_message_text(self, value: JsonValue | None) -> str:
        if not isinstance(value, list):
            return ""
        parts: list[str] = []
        for raw in value:
            item = self._mapping(raw)
            if (
                item is not None
                and item.get("type") == "text"
                and isinstance(item.get("text"), str)
            ):
                parts.append(cast(str, item["text"]))
        return "\n".join(parts)

    def _error_message(self, value: JsonValue | None) -> str | None:
        mapping = self._mapping(value)
        if mapping is None:
            return None
        message = mapping.get("message")
        return str(message)[:512] if message is not None else None

    def _bounded(self, value: str, limit: int) -> str:
        """限制浏览器产品事件正文，避免单个上游 item 造成无界内存。"""

        if len(value) <= limit:
            return value
        marker = "\n\n[内容已截断，请在本机 Codex 中查看完整内容。]"
        return f"{value[: max(0, limit - len(marker))]}{marker}"

    def _map_plan_steps(self, values: list[JsonValue]) -> tuple[CodexPlanStepSnapshot, ...]:
        """把官方 plan 数组收敛为稳定步骤状态。"""

        steps: list[CodexPlanStepSnapshot] = []
        for value in values:
            mapping = self._mapping(value)
            if mapping is None:
                continue
            step = mapping.get("step")
            status = mapping.get("status")
            if not isinstance(step, str) or not step:
                continue
            try:
                typed_status = CodexPlanStepStatus(str(status))
            except ValueError:
                typed_status = CodexPlanStepStatus.PENDING
            steps.append(
                CodexPlanStepSnapshot(
                    step=self._bounded(step, 4_096),
                    status=typed_status,
                )
            )
        return tuple(steps)

    def _parse_diff(self, value: str) -> CodexDiffSnapshot:
        """把官方 unified diff 解析为按文件和 hunk 分组的产品模型。"""

        source = value[:MAX_PRODUCT_TEXT_CHARS]
        source_truncated = len(value) > len(source)
        lines = source.splitlines()
        file_segments: list[list[str]] = []
        current: list[str] = []
        for line in lines:
            if line.startswith("diff --git ") and current:
                file_segments.append(current)
                current = []
            current.append(line)
        if current:
            file_segments.append(current)
        files = tuple(
            self._parse_diff_file(segment) for segment in file_segments[:MAX_PRODUCT_DIFF_FILES]
        )
        return CodexDiffSnapshot(
            files=files,
            total_characters=len(value),
            truncated=(
                source_truncated
                or len(file_segments) > MAX_PRODUCT_DIFF_FILES
                or any(item.truncated for item in files)
            ),
        )

    def _parse_diff_file(self, lines: list[str]) -> CodexDiffFileSnapshot:
        """解析单个 unified diff 文件段并计算行号。"""

        old_path = self._read_diff_header_path(lines, "--- ")
        new_path = self._read_diff_header_path(lines, "+++ ")
        change_kind = CodexDiffChangeKind.MODIFIED
        if old_path == "/dev/null":
            change_kind = CodexDiffChangeKind.ADDED
        elif new_path == "/dev/null":
            change_kind = CodexDiffChangeKind.DELETED
        elif any(line.startswith("rename from ") for line in lines):
            change_kind = CodexDiffChangeKind.RENAMED
        path = new_path if new_path not in {None, "/dev/null"} else old_path
        sanitized_path = self._sanitize_diff_path(path)
        sanitized_old_path = (
            self._sanitize_diff_path(old_path) if old_path not in {None, "/dev/null"} else None
        )
        binary = any(
            line.startswith("Binary files ") or line == "GIT binary patch" for line in lines
        )
        hunks: list[CodexDiffHunkSnapshot] = []
        index = 0
        while index < len(lines):
            match = DIFF_HUNK_HEADER_PATTERN.match(lines[index])
            if match is None:
                index += 1
                continue
            header = lines[index][:512]
            old_line = int(match.group("old_start"))
            new_line = int(match.group("new_start"))
            old_end = old_line + int(match.group("old_count") or "1")
            new_end = new_line + int(match.group("new_count") or "1")
            index += 1
            parsed_lines: list[CodexDiffLineSnapshot] = []
            while index < len(lines) and not lines[index].startswith("@@ "):
                if old_line >= old_end and new_line >= new_end:
                    break
                raw_line = lines[index]
                if raw_line.startswith("diff --git "):
                    break
                if raw_line.startswith("+"):
                    parsed_lines.append(
                        CodexDiffLineSnapshot(
                            kind=CodexDiffLineKind.ADDITION,
                            content=raw_line[1:][:MAX_PRODUCT_DIFF_LINE_CHARS],
                            new_line_number=max(new_line, 1),
                        )
                    )
                    new_line += 1
                elif raw_line.startswith("-"):
                    parsed_lines.append(
                        CodexDiffLineSnapshot(
                            kind=CodexDiffLineKind.DELETION,
                            content=raw_line[1:][:MAX_PRODUCT_DIFF_LINE_CHARS],
                            old_line_number=max(old_line, 1),
                        )
                    )
                    old_line += 1
                elif raw_line.startswith(" "):
                    content = raw_line[1:]
                    parsed_lines.append(
                        CodexDiffLineSnapshot(
                            kind=CodexDiffLineKind.CONTEXT,
                            content=content[:MAX_PRODUCT_DIFF_LINE_CHARS],
                            old_line_number=max(old_line, 1),
                            new_line_number=max(new_line, 1),
                        )
                    )
                    old_line += 1
                    new_line += 1
                index += 1
            hunks.append(
                CodexDiffHunkSnapshot(
                    header=header,
                    old_start=int(match.group("old_start")),
                    new_start=int(match.group("new_start")),
                    lines=tuple(parsed_lines[:MAX_PRODUCT_DIFF_LINES_PER_FILE]),
                )
            )
        total_lines = sum(len(item.lines) for item in hunks)
        return CodexDiffFileSnapshot(
            path=sanitized_path,
            old_path=sanitized_old_path,
            change_kind=change_kind,
            binary=binary,
            large=(
                len("\n".join(lines)) > MAX_PRODUCT_TEXT_CHARS
                or total_lines > MAX_PRODUCT_DIFF_LINES_PER_FILE
            ),
            truncated=total_lines > MAX_PRODUCT_DIFF_LINES_PER_FILE,
            hunks=tuple(hunks),
        )

    def _read_diff_header_path(self, lines: list[str], prefix: str) -> str | None:
        for line in lines:
            if line.startswith(prefix):
                return line[len(prefix) :].split("\t", maxsplit=1)[0]
        return None

    def _sanitize_diff_path(self, value: str | None) -> str:
        if value is None:
            return HIDDEN_DIFF_PATH
        normalized = value.replace("\\", "/")
        if normalized.startswith(("a/", "b/")):
            normalized = normalized[2:]
        path_parts = normalized.split("/")
        if (
            normalized.startswith("/")
            or ":" in path_parts[0]
            or any(part in {"", ".", ".."} for part in path_parts)
        ):
            return HIDDEN_DIFF_PATH
        return normalized[:1_024]
