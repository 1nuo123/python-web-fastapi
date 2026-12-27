"""官方 App Server notification 到产品契约的窄 adapter。"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Literal, cast

from pydantic import JsonValue, TypeAdapter, ValidationError

from src.core.codex_contract.agent_history_window_contract import AgentHistoryWindowResult
from src.core.codex_contract.app_server_jsonrpc_contract import AppServerErrorKind
from src.core.codex_contract.app_server_product_contract import (
    APP_SERVER_PRODUCT_MAX_TEXT_CHARS,
    AppServerAgentMessageItem,
    AppServerCommandItem,
    AppServerContextCompactionItem,
    AppServerDiffChangedDetail,
    AppServerDiffItem,
    AppServerFileChange,
    AppServerItemChangedDetail,
    AppServerItemDeltaDetail,
    AppServerNoticeItem,
    AppServerPlanChangedDetail,
    AppServerPlanItem,
    AppServerPlanStep,
    AppServerProductNotification,
    AppServerProductNotificationHeader,
    AppServerProductTimelineItem,
    AppServerProtocolAdaptationResult,
    AppServerProtocolWarningReason,
    AppServerThreadChangedDetail,
    AppServerThreadMetadataChangedDetail,
    AppServerThreadProductSnapshot,
    AppServerThreadReadProductResult,
    AppServerTurnChangedDetail,
    AppServerTurnProductSnapshot,
    AppServerUserMessageItem,
    AppServerWarningDetail,
    parse_app_server_client_operation_id,
)
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerNotificationName,
)
from src.core.codex_contract.app_server_used_contract import is_app_server_turn_terminal
from src.core.codex_contract.model_catalog_contract import CodexEffectiveExecutionSettings
from src.core.codex_contract.thread_contract import (
    CODEX_THREAD_TITLE_MAX_LENGTH,
    CodexPlanStepStatus,
)
from src.infrastructure.codex_agent.app_server_manifest_registry import AppServerManifestRegistry

APP_SERVER_RESPONSE_HISTORY_STATUS_FIELD = "historyStatus"
APP_SERVER_RESPONSE_HISTORY_OMITTED = "omitted_too_large"
APP_SERVER_RESPONSE_HISTORY_COMPLETE = "complete"
APP_SERVER_PRODUCT_TEXT_TRUNCATION_MARKER = "\n\n[内容已截断，请在本机 Codex 中查看完整内容。]"


# 仅用于合并新增值的提示，不参与接收判定或授权。
_KNOWN_RATE_VALUES = {
    "planType": frozenset(
        "free go plus pro prolite promax team self_serve_business_prolite self_serve_business_usage_based business ent26 hc_consumption law finserv enterprise_cbp_automation enterprise_cbp_usage_based enterprise edu edu_plus edu_pro sci sci_plus unknown".split()
    ),
    "rateLimitReachedType": frozenset(
        "rate_limit_reached workspace_owner_credits_depleted workspace_member_credits_depleted workspace_owner_usage_limit_reached workspace_member_usage_limit_reached".split()
    ),
}


class AppServerUnknownItemTypeError(ValueError):
    """App Server 返回了尚未冻结的条目类型。"""


class AppServerProtocolAdapter:
    """只映射产品 catalog 中已审核的通知字段。"""

    def __init__(
        self,
        *,
        codex_version: str | None = None,
        manifest_registry: AppServerManifestRegistry | None = None,
    ) -> None:
        self._warned_fields: set[str] = set()

    def adapt_notification(
        self,
        *,
        method: str,
        params: JsonValue,
        emitted_at_ms: int | None = None,
    ) -> AppServerProtocolAdaptationResult:
        """未知或损坏 payload 只返回原因码，不携带原始正文。"""

        try:
            notification_method = AppServerNotificationName(method)
        except ValueError:
            return AppServerProtocolAdaptationResult(
                warning_reason=AppServerProtocolWarningReason.UNKNOWN_NOTIFICATION,
                warning_method=method,
            )
        if not isinstance(params, Mapping):
            return self._malformed(method)
        mapping = cast(Mapping[str, JsonValue], params)
        try:
            detail = self._build_detail(notification_method, mapping)
            return AppServerProtocolAdaptationResult(
                notification=AppServerProductNotification(
                    header=AppServerProductNotificationHeader(
                        method=notification_method,
                        emitted_at_ms=emitted_at_ms,
                    ),
                    detail=detail,
                )
            )
        except AppServerUnknownItemTypeError:
            return AppServerProtocolAdaptationResult(
                warning_reason=AppServerProtocolWarningReason.UNKNOWN_ENUM,
                warning_method=method,
            )
        except (KeyError, TypeError, ValueError, ValidationError):
            return self._malformed(method)

    def adapt_thread_read_result(self, result: JsonValue) -> AppServerThreadReadProductResult:
        """把官方 thread/read 响应收窄为不含本机路径的强类型结果。"""

        if not isinstance(result, Mapping):
            raise ValueError("thread/read响应必须是对象。")
        mapping = cast(Mapping[str, JsonValue], result)
        thread = self._read_mapping(mapping, "thread")
        thread_id = self._read_string(thread, "id")
        raw_turns = thread.get("turns")
        if not isinstance(raw_turns, list):
            raise ValueError("thread/read响应缺少turns数组。")
        turns = tuple(
            self._to_thread_read_turn(cast(Mapping[str, JsonValue], raw_turn))
            for raw_turn in raw_turns
            if isinstance(raw_turn, Mapping)
        )
        history_status = (
            APP_SERVER_RESPONSE_HISTORY_OMITTED
            if mapping.get(APP_SERVER_RESPONSE_HISTORY_STATUS_FIELD)
            == APP_SERVER_RESPONSE_HISTORY_OMITTED
            else APP_SERVER_RESPONSE_HISTORY_COMPLETE
        )
        return AppServerThreadReadProductResult(
            thread=self._to_thread_snapshot(thread, thread_id),
            turns=turns,
            history_window=AgentHistoryWindowResult.model_validate(mapping["historyWindow"])
            if mapping.get("historyWindow") is not None
            else None,
            history_status=cast(
                Literal["complete", "omitted_too_large"],
                history_status,
            ),
        )

    def _build_detail(
        self,
        method: AppServerNotificationName,
        params: Mapping[str, JsonValue],
    ) -> (
        AppServerThreadChangedDetail
        | AppServerThreadMetadataChangedDetail
        | AppServerTurnChangedDetail
        | AppServerItemChangedDetail
        | AppServerItemDeltaDetail
        | AppServerPlanChangedDetail
        | AppServerDiffChangedDetail
        | AppServerWarningDetail
    ):
        if method in {
            AppServerNotificationName.THREAD_STARTED,
            AppServerNotificationName.THREAD_STATUS_CHANGED,
        }:
            thread = self._read_mapping(params, "thread")
            thread_id = self._read_string(params, "threadId", fallback=thread.get("id"))
            status = self._read_status(params.get("status", thread.get("status")))
            return AppServerThreadChangedDetail(
                thread=self._to_thread_snapshot(thread, thread_id, status=status)
            )
        if method == AppServerNotificationName.THREAD_NAME_UPDATED:
            return AppServerThreadMetadataChangedDetail(
                thread_id=self._read_string(params, "threadId"),
                display_name=self._bounded_optional_text(
                    params.get("threadName"), limit=CODEX_THREAD_TITLE_MAX_LENGTH
                ),
            )
        if method == AppServerNotificationName.THREAD_SETTINGS_UPDATED:
            settings = self._read_mapping(params, "threadSettings")
            return AppServerThreadMetadataChangedDetail(
                thread_id=self._read_string(params, "threadId"),
                execution_settings=CodexEffectiveExecutionSettings(
                    model=self._read_string(settings, "model"),
                    model_provider=self._read_string(settings, "modelProvider"),
                    reasoning_effort=self._read_optional_string(settings.get("effort")),
                ),
            )
        if method in {
            AppServerNotificationName.THREAD_ARCHIVED,
            AppServerNotificationName.THREAD_UNARCHIVED,
        }:
            return AppServerThreadMetadataChangedDetail(
                thread_id=self._read_string(params, "threadId"),
                archived=method is AppServerNotificationName.THREAD_ARCHIVED,
            )
        if method in {
            AppServerNotificationName.TURN_STARTED,
            AppServerNotificationName.TURN_COMPLETED,
        }:
            turn = self._read_mapping(params, "turn")
            status = self._read_status(turn.get("status"))
            supported = (
                is_app_server_turn_terminal(status)
                if method == AppServerNotificationName.TURN_COMPLETED
                else status == "inProgress"
            )
            if not supported:
                raise ValueError("App Server核心turn状态尚未适配。")
            return AppServerTurnChangedDetail(
                thread_id=self._read_string(params, "threadId"),
                turn_id=self._read_string(turn, "id"),
                status=status,
            )
        if method == AppServerNotificationName.FILE_PATCH_UPDATED:
            return AppServerItemChangedDetail(
                thread_id=self._read_string(params, "threadId"),
                turn_id=self._read_string(params, "turnId"),
                status="started",
                item=self._to_timeline_item(
                    {
                        "id": self._read_string(params, "itemId"),
                        "type": "fileChange",
                        "status": "inProgress",
                        "changes": params.get("changes"),
                    }
                ),
            )
        if method in {
            AppServerNotificationName.ITEM_STARTED,
            AppServerNotificationName.ITEM_COMPLETED,
        }:
            item = self._read_mapping(params, "item")
            return AppServerItemChangedDetail(
                thread_id=self._read_string(params, "threadId"),
                turn_id=self._read_optional_string(params.get("turnId")),
                status=(
                    "completed" if method == AppServerNotificationName.ITEM_COMPLETED else "started"
                ),
                item=self.adapt_timeline_item(item),
            )
        if method in {
            AppServerNotificationName.AGENT_MESSAGE_DELTA,
            AppServerNotificationName.COMMAND_OUTPUT_DELTA,
            AppServerNotificationName.FILE_OUTPUT_DELTA,
        }:
            return AppServerItemDeltaDetail(
                thread_id=self._read_string(params, "threadId"),
                turn_id=self._read_string(params, "turnId"),
                item_id=self._read_string(params, "itemId"),
                delta=self._read_string(params, "delta"),
            )
        if method == AppServerNotificationName.TURN_PLAN_UPDATED:
            plan = params.get("plan")
            if not isinstance(plan, list):
                raise ValueError("App Server计划字段必须是数组。")
            return AppServerPlanChangedDetail(
                thread_id=self._read_string(params, "threadId"),
                turn_id=self._read_string(params, "turnId"),
                explanation=self._bounded_optional_text(params.get("explanation")),
                steps=self._to_plan_steps(plan),
            )
        if method == AppServerNotificationName.TURN_DIFF_UPDATED:
            diff = params.get("diff")
            if not isinstance(diff, str):
                raise ValueError("App Server diff字段必须是字符串。")
            return AppServerDiffChangedDetail(
                thread_id=self._read_string(params, "threadId"),
                turn_id=self._read_string(params, "turnId"),
                unified_diff=self._bounded_text(diff),
                truncated=len(diff) > APP_SERVER_PRODUCT_MAX_TEXT_CHARS,
            )
        if method == AppServerNotificationName.REMOTE_CONTROL_STATUS_CHANGED:
            # 该通知没有产品正文；仍严格校验官方必填字段，避免把任意未知
            # payload 当作合法事件，同时只向控制面投影有限状态摘要。
            self._read_string(params, "installationId")
            self._read_string(params, "serverName")
            status = self._read_string(params, "status")
            if status not in {"disabled", "connecting", "connected", "errored"}:
                raise ValueError("remoteControl/status/changed状态不在官方枚举内。")
            return AppServerWarningDetail(reason_code=method.value, error_code=status)
        if method == AppServerNotificationName.MCP_SERVER_STARTUP_STATUS_UPDATED:
            # MCP 启动失败的 error 可能含连接配置或服务端细节。产品只需要知道
            # 官方状态枚举，仍校验所有结构字段但绝不投影原始错误文本。
            self._read_string(params, "name")
            status = self._read_string(params, "status")
            if status not in {"starting", "ready", "failed", "cancelled"}:
                raise ValueError("mcpServer/startupStatus/updated状态不在官方枚举内。")
            self._read_optional_string(params.get("threadId"))
            self._read_optional_string(params.get("error"))
            failure_reason = self._read_optional_string(params.get("failureReason"))
            if failure_reason not in {None, "reauthenticationRequired"}:
                raise ValueError("mcpServer/startupStatus/updated失败原因不在官方枚举内。")
            return AppServerWarningDetail(reason_code=method.value, error_code=status)
        if method == AppServerNotificationName.ACCOUNT_RATE_LIMITS_UPDATED:
            # 额度快照由 App Server 在回合期间高频推送。产品不保存账户额度，
            # 但必须验证完整官方结构，避免未审核的账户数据进入事件流。
            rate_limits = self._read_required_mapping(params, "rateLimits")
            self._validate_rate_limit_snapshot(rate_limits)
            reached_type = self._read_required_nullable_string(
                rate_limits,
                "rateLimitReachedType",
            )
            return AppServerWarningDetail(
                reason_code=method.value,
                error_code=reached_type,
            )
        if method == AppServerNotificationName.ERROR:
            error = params.get("error")
            kind = AppServerErrorKind.from_error_data(error)
            if kind is not None:
                return AppServerWarningDetail(reason_code=kind.value, error_code=kind.value)
        error_code = self._read_optional_string(params.get("code"))
        return AppServerWarningDetail(reason_code=method.value, error_code=error_code)

    def _read_mapping(
        self,
        mapping: Mapping[str, JsonValue],
        key: str,
    ) -> Mapping[str, JsonValue]:
        value = mapping.get(key)
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("App Server字段必须是对象。")
        return cast(Mapping[str, JsonValue], value)

    def _read_required_mapping(
        self,
        mapping: Mapping[str, JsonValue],
        key: str,
    ) -> Mapping[str, JsonValue]:
        """读取必填对象，避免缺失字段被当作空对象接受。"""

        value = mapping.get(key)
        if not isinstance(value, Mapping):
            raise ValueError("App Server必填字段必须是对象。")
        return cast(Mapping[str, JsonValue], value)

    def _read_string(
        self,
        mapping: Mapping[str, JsonValue],
        key: str,
        *,
        fallback: JsonValue | None = None,
    ) -> str:
        value = mapping.get(key, fallback)
        if not isinstance(value, str) or not value:
            raise ValueError("App Server字段缺少非空字符串。")
        return value

    def _read_optional_string(self, value: JsonValue | None) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str) or not value:
            raise ValueError("App Server可选字段不是非空字符串。")
        return value

    def _read_required_nullable_string(
        self,
        mapping: Mapping[str, JsonValue],
        key: str,
    ) -> str | None:
        """读取 schema 中必填但允许 null 的字符串字段。"""

        if key not in mapping:
            raise ValueError("App Server必填字段缺失。")
        value = mapping[key]
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError("App Server字段必须是非空字符串或null。")
        return value

    def _read_required_nullable_boolean(
        self,
        mapping: Mapping[str, JsonValue],
        key: str,
    ) -> bool | None:
        """读取 schema 中必填但允许 null 的布尔字段。"""

        if key not in mapping:
            raise ValueError("App Server必填字段缺失。")
        value = mapping[key]
        if value is None:
            return None
        if not isinstance(value, bool):
            raise ValueError("App Server字段必须是布尔值或null。")
        return value

    def _read_required_nullable_number(
        self,
        mapping: Mapping[str, JsonValue],
        key: str,
    ) -> int | float | None:
        """读取 schema 中必填但允许 null 的数值字段。"""

        if key not in mapping:
            raise ValueError("App Server必填字段缺失。")
        value = mapping[key]
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("App Server字段必须是数值或null。")
        return value

    def _read_required_boolean(
        self,
        mapping: Mapping[str, JsonValue],
        key: str,
    ) -> bool:
        """读取 schema 中不允许缺失或 null 的布尔字段。"""

        value = self._read_required_nullable_boolean(mapping, key)
        if value is None:
            raise ValueError("App Server字段不允许为null。")
        return value

    def _read_required_number(
        self,
        mapping: Mapping[str, JsonValue],
        key: str,
    ) -> int | float:
        """读取 schema 中不允许缺失或 null 的数值字段。"""

        value = self._read_required_nullable_number(mapping, key)
        if value is None:
            raise ValueError("App Server字段不允许为null。")
        return value

    def _validate_rate_limit_snapshot(self, snapshot: Mapping[str, JsonValue]) -> None:
        """校验官方额度快照，但不向产品层暴露账户额度内容。"""

        self._read_required_nullable_string(snapshot, "limitId")
        self._read_required_nullable_string(snapshot, "limitName")
        self._validate_nullable_rate_limit_window(snapshot, "primary")
        self._validate_nullable_rate_limit_window(snapshot, "secondary")
        self._validate_nullable_credits_snapshot(snapshot, "credits")
        self._validate_nullable_spend_control_snapshot(snapshot, "individualLimit")
        self._read_required_nullable_boolean(snapshot, "spendControlReached")
        for key in ("planType", "rateLimitReachedType"):
            value = self._read_required_nullable_string(snapshot, key)
            if value is not None and len(value) > 128:
                raise ValueError("额度字段超长。")
            if (
                value is not None
                and value not in _KNOWN_RATE_VALUES[key]
                and key not in self._warned_fields
            ):
                self._warned_fields.add(key)
                logging.getLogger(__name__).warning("保留上游开放枚举字段 %s，未用于授权。", key)

    def _validate_nullable_rate_limit_window(
        self,
        snapshot: Mapping[str, JsonValue],
        key: str,
    ) -> None:
        """校验一个可空额度窗口的官方字段。"""

        if key not in snapshot:
            raise ValueError("account/rateLimits/updated额度窗口缺失。")
        value = snapshot[key]
        if value is None:
            return
        if not isinstance(value, Mapping):
            raise ValueError("account/rateLimits/updated额度窗口必须是对象或null。")
        window = cast(Mapping[str, JsonValue], value)
        self._read_required_number(window, "usedPercent")
        self._read_required_nullable_number(window, "windowDurationMins")
        self._read_required_nullable_number(window, "resetsAt")

    def _validate_nullable_credits_snapshot(
        self,
        snapshot: Mapping[str, JsonValue],
        key: str,
    ) -> None:
        """校验可空 credits 对象；余额文本不离开协议边界。"""

        if key not in snapshot:
            raise ValueError("account/rateLimits/updated credits字段缺失。")
        value = snapshot[key]
        if value is None:
            return
        if not isinstance(value, Mapping):
            raise ValueError("account/rateLimits/updated credits必须是对象或null。")
        credits = cast(Mapping[str, JsonValue], value)
        self._read_required_boolean(credits, "hasCredits")
        self._read_required_boolean(credits, "unlimited")
        self._read_required_nullable_string(credits, "balance")

    def _validate_nullable_spend_control_snapshot(
        self,
        snapshot: Mapping[str, JsonValue],
        key: str,
    ) -> None:
        """校验可空 spend-control 对象，阻止额度文本进入产品模型。"""

        if key not in snapshot:
            raise ValueError("account/rateLimits/updated spend-control字段缺失。")
        value = snapshot[key]
        if value is None:
            return
        if not isinstance(value, Mapping):
            raise ValueError("account/rateLimits/updated spend-control必须是对象或null。")
        spend_control = cast(Mapping[str, JsonValue], value)
        if self._read_required_nullable_string(spend_control, "limit") is None:
            raise ValueError("account/rateLimits/updated spend-control limit不允许为null。")
        if self._read_required_nullable_string(spend_control, "used") is None:
            raise ValueError("account/rateLimits/updated spend-control used不允许为null。")
        self._read_required_number(spend_control, "remainingPercent")
        self._read_required_number(spend_control, "resetsAt")

    def _read_status(self, value: JsonValue | None) -> str:
        if isinstance(value, str) and value:
            return value
        if isinstance(value, Mapping):
            status_type = cast(Mapping[str, object], value).get("type")
            if isinstance(status_type, str) and status_type:
                return status_type
        raise ValueError("App Server状态字段不受支持。")

    def _to_thread_snapshot(
        self,
        thread: Mapping[str, JsonValue],
        thread_id: str,
        *,
        status: str | None = None,
    ) -> AppServerThreadProductSnapshot:
        """只提取浏览器线程索引需要的官方字段。"""

        return AppServerThreadProductSnapshot(
            thread_id=thread_id,
            display_name=self._bounded_optional_text(
                thread.get("name") or thread.get("preview"), limit=CODEX_THREAD_TITLE_MAX_LENGTH
            ),
            model_id=None,
            model_provider=self._read_optional_string(thread.get("modelProvider")),
            status=status or self._read_status(thread.get("status")),
            archived=archived if isinstance(archived := thread.get("archived"), bool) else None,
            created_at=self._read_optional_timestamp(thread.get("createdAt")),
            updated_at=self._read_optional_timestamp(thread.get("updatedAt")),
            recency_at=self._read_optional_timestamp(thread.get("recencyAt")),
        )

    def _to_thread_read_turn(
        self,
        turn: Mapping[str, JsonValue],
    ) -> AppServerTurnProductSnapshot:
        """把一个官方 turn 转为有界产品正文。"""

        raw_items = turn.get("items")
        if not isinstance(raw_items, list):
            raise ValueError("thread/read turn缺少items数组。")
        error = turn.get("error")
        error_message = None
        if isinstance(error, Mapping):
            error_mapping = cast(Mapping[str, JsonValue], error)
            kind = AppServerErrorKind.from_error_data(dict(error_mapping))
            error_message = (
                kind.description
                if kind is not None
                else self._bounded_optional_text(error_mapping.get("message"), limit=512)
            )
        items: list[AppServerProductTimelineItem] = []
        if isinstance(turn.get("productItems"), list):
            items.extend(
                TypeAdapter(list[AppServerProductTimelineItem]).validate_python(
                    turn["productItems"]
                )
            )
        for raw_item in raw_items:
            if not isinstance(raw_item, Mapping):
                continue
            items.append(self.adapt_timeline_item(cast(Mapping[str, JsonValue], raw_item)))
        return AppServerTurnProductSnapshot(
            turn_id=self._read_string(turn, "id"),
            status=self._read_status(turn.get("status")),
            started_at=self._read_optional_timestamp(turn.get("startedAt")),
            completed_at=self._read_optional_timestamp(turn.get("completedAt")),
            error_message=error_message,
            items=tuple(items),
        )

    def adapt_timeline_item(self, item: Mapping[str, JsonValue]) -> AppServerProductTimelineItem:
        product = self._to_timeline_item(item)
        descriptor = item.get("contentDescriptor")
        if descriptor is not None:
            return type(product).model_validate(
                {**product.model_dump(mode="json"), "content": descriptor}
            )
        return product

    def _to_timeline_item(
        self,
        item: Mapping[str, JsonValue],
    ) -> AppServerProductTimelineItem:
        """映射已审核的官方 item 联合并隐藏路径类字段。"""

        item_id = self._read_string(item, "id")
        item_type = self._read_string(item, "type")
        if item_type == "userMessage":
            return AppServerUserMessageItem(
                item_id=item_id,
                text=self._read_user_message_text(item.get("content")),
                client_operation_id=parse_app_server_client_operation_id(item.get("clientId")),
            )
        if item_type == "agentMessage":
            return AppServerAgentMessageItem(
                item_id=item_id,
                text=self._bounded_text(self._read_optional_string(item.get("text")) or ""),
            )
        if item_type == "reasoning":
            summary = item.get("summary")
            summary_text = (
                "\n".join(value for value in summary if isinstance(value, str))
                if isinstance(summary, list)
                else ""
            )
            return AppServerNoticeItem(
                item_id=item_id,
                label="reasoning",
                text=self._bounded_text(summary_text),
            )
        if item_type == "contextCompaction":
            return AppServerContextCompactionItem(item_id=item_id)
        if item_type == "imageGeneration":
            # Both durable fileId and legacy inline result stay local. A notice
            # preserves history identity without exposing payloads or paths.
            return AppServerNoticeItem(
                item_id=item_id,
                label="imageGeneration",
                text="此条目包含生成图片，请在本机 Codex 中查看。",
            )
        if item_type == "plan":
            return AppServerPlanItem(
                item_id=item_id,
                explanation=self._bounded_text(self._read_optional_string(item.get("text")) or ""),
            )
        if item_type == "commandExecution":
            return AppServerCommandItem(
                item_id=item_id,
                command=self._read_optional_string(item.get("command")) or "",
                output=self._bounded_text(
                    self._read_optional_string(item.get("aggregatedOutput")) or ""
                ),
                exit_code=self._read_optional_int(item.get("exitCode")),
                status=self._read_tool_status(item.get("status")),
            )
        if item_type == "fileChange":
            changes = item.get("changes")
            diffs: list[str] = []
            structured_changes: list[AppServerFileChange] = []
            if isinstance(changes, list):
                for change in changes:
                    if not isinstance(change, Mapping):
                        continue
                    change_mapping = cast(Mapping[str, JsonValue], change)
                    path = change_mapping.get("path")
                    kind = change_mapping.get("kind")
                    diff = change_mapping.get("diff")
                    if not isinstance(path, str) or not path:
                        continue
                    if not isinstance(kind, Mapping):
                        continue
                    kind_mapping = cast(Mapping[str, JsonValue], kind)
                    kind_type = kind_mapping.get("type")
                    move_path = kind_mapping.get("move_path")
                    if kind_type == "add":
                        normalized_kind: Literal["added", "modified", "deleted", "renamed"] = (
                            "added"
                        )
                    elif kind_type == "delete":
                        normalized_kind = "deleted"
                    elif kind_type == "update" and isinstance(move_path, str) and move_path:
                        normalized_kind = "renamed"
                    elif kind_type == "update":
                        normalized_kind = "modified"
                    else:
                        continue
                    bounded_diff = self._bounded_text(diff) if isinstance(diff, str) else ""
                    diffs.append(bounded_diff)
                    structured_changes.append(
                        AppServerFileChange(
                            path=move_path
                            if normalized_kind == "renamed" and isinstance(move_path, str)
                            else path,
                            change_kind=normalized_kind,
                            diff=bounded_diff,
                            old_path=(
                                path
                                if normalized_kind == "renamed"
                                and isinstance(move_path, str)
                                and move_path
                                else None
                            ),
                        )
                    )
            return AppServerDiffItem(
                item_id=item_id,
                unified_diff=self._bounded_text("\n".join(diffs)),
                status=self._read_tool_status(item.get("status")),
                changes=tuple(structured_changes),
            )
        if any(
            token in item_type.casefold()
            for token in ("approval", "serverrequest", "permission", "control")
        ):
            raise AppServerUnknownItemTypeError("审批或控制请求不得作为普通条目展示。")
        summary = item.get("summary") or item.get("text")
        return AppServerNoticeItem(
            item_id=item_id,
            label=item_type[:64],
            text=summary[:512]
            if isinstance(summary, str)
            else "暂不支持此条目，请在本机 Codex 中查看。",
        )

    def _read_tool_status(
        self,
        value: JsonValue | None,
    ) -> Literal["inProgress", "completed", "failed", "declined"]:
        """只接受冻结协议列出的工具 item 状态。"""

        status = self._read_status(value)
        if status not in {"inProgress", "completed", "failed", "declined"}:
            raise ValueError("App Server工具条目状态不受支持。")
        return cast(Literal["inProgress", "completed", "failed", "declined"], status)

    def _to_plan_steps(self, values: list[JsonValue]) -> tuple[AppServerPlanStep, ...]:
        """把官方计划数组转换为封闭状态集合。"""

        steps: list[AppServerPlanStep] = []
        for value in values:
            if not isinstance(value, Mapping):
                continue
            mapping = cast(Mapping[str, JsonValue], value)
            status = CodexPlanStepStatus(self._read_string(mapping, "status"))
            steps.append(
                AppServerPlanStep(
                    step=self._bounded_text(self._read_string(mapping, "step"), limit=4_096),
                    status=status,
                )
            )
        return tuple(steps)

    def _read_user_message_text(self, value: JsonValue | None) -> str:
        """只保留用户输入联合中的 text 项。"""

        if not isinstance(value, list):
            raise ValueError("用户消息content必须是数组。")
        parts: list[str] = []
        for raw_item in value:
            if not isinstance(raw_item, Mapping):
                raise ValueError("用户消息content条目必须是对象。")
            item = cast(Mapping[str, JsonValue], raw_item)
            if item.get("type") == "text":
                parts.append(self._read_string(item, "text"))
        return self._bounded_text("\n".join(parts))

    def _bounded_optional_text(
        self,
        value: JsonValue | None,
        *,
        limit: int = APP_SERVER_PRODUCT_MAX_TEXT_CHARS,
    ) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("App Server文本字段必须是字符串。")
        return self._bounded_text(value, limit=limit)

    def _bounded_text(
        self,
        value: str,
        *,
        limit: int = APP_SERVER_PRODUCT_MAX_TEXT_CHARS,
    ) -> str:
        if len(value) <= limit:
            return value
        marker = APP_SERVER_PRODUCT_TEXT_TRUNCATION_MARKER
        return f"{value[: max(0, limit - len(marker))]}{marker}"

    def _read_optional_timestamp(self, value: JsonValue | None) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError("App Server时间戳字段不受支持。")
        return float(value)

    def _read_optional_int(self, value: JsonValue | None) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("App Server整数字段不受支持。")
        return value

    def _malformed(self, method: str) -> AppServerProtocolAdaptationResult:
        return AppServerProtocolAdaptationResult(
            warning_reason=AppServerProtocolWarningReason.MALFORMED_PAYLOAD,
            warning_method=method,
        )
