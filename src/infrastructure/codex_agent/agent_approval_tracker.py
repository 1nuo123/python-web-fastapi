"""Agent 审批生命周期、有界文件变更摘要缓存与代次收口追踪器。"""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import Final, Literal, Protocol, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import JsonValue, ValidationError

from src.core.codex_contract.agent_protocol_contract import CodexAgentCommand
from src.core.codex_contract.agent_protocol_v2_contract import (
    AgentApprovalDisplaySummary,
    AgentApprovalOpenedEventDetail,
    AgentApprovalResolvedEventDetail,
    AgentEventDetail,
    AgentPendingApprovalSnapshot,
    AgentProtocolWarningEventDetail,
)
from src.core.codex_contract.app_server_jsonrpc_contract import (
    JsonRpcId,
)
from src.core.codex_contract.app_server_product_contract import (
    AppServerDiffItem,
    AppServerItemChangedDetail,
)
from src.core.codex_contract.approval_contract import (
    CodexApprovalCommandAction,
    CodexApprovalDecision,
    CodexApprovalFileChange,
    CodexApprovalRiskLevel,
)
from src.core.codex_contract.connection_session_contract import (
    CodexConnectionFrameTooLargeError,
)
from src.infrastructure.codex_agent.agent_app_server_coordinator import (
    AgentGenerationFence,
)
from src.infrastructure.codex_agent.app_server_jsonrpc_client import AppServerProtocolWarning

MAX_CACHED_FILE_CHANGE_ITEMS: Final[int] = 512
MAX_CACHED_FILE_CHANGE_BYTES: Final[int] = 16 * 1024 * 1024

ApprovalEventEmitter = Callable[[AgentEventDetail, str], Awaitable[None]]
ApprovalWarningEmitter = Callable[[AppServerProtocolWarning, str], Awaitable[None]]
TrustedRootResolver = Callable[[str], Path | None]


class AppServerApprovalClientPort(Protocol):
    """审批回执所需的 JSON-RPC 应答客户端协议。"""

    async def reply(self, request_id: JsonRpcId, result: JsonValue) -> None: ...

    async def reply_error(
        self,
        request_id: JsonRpcId,
        *,
        code: int,
        message: str,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class PendingAgentApproval:
    """只在当前 App Server 代次有效的审批 RPC 关联。"""

    request_id: JsonRpcId
    approval_id: UUID
    method: str
    app_server_instance_id: str
    approval_kind: Literal["command", "file_change", "permissions"]
    thread_id: str
    turn_id: str
    item_id: str
    payload_digest: str
    display: AgentApprovalDisplaySummary
    expires_at: datetime
    requested_permissions: JsonValue | None = None
    proposed_execpolicy_amendment: tuple[str, ...] = ()
    proposed_network_policy_amendments: tuple[dict[str, JsonValue], ...] = ()
    file_change_digest: str | None = None
    version: int = 1


class AgentApprovalTracker:
    """管理 PendingAgentApproval 生命周期与 512 条 / 16 MiB 有界文件变更缓存。"""

    def __init__(
        self,
        *,
        fence: AgentGenerationFence,
        event_emitter: ApprovalEventEmitter,
        warning_emitter: ApprovalWarningEmitter,
        trusted_root_resolver: TrustedRootResolver | None = None,
        max_file_change_items: int = MAX_CACHED_FILE_CHANGE_ITEMS,
        max_file_change_bytes: int = MAX_CACHED_FILE_CHANGE_BYTES,
    ) -> None:
        if max_file_change_items <= 0:
            raise ValueError("文件变更摘要缓存条目上限必须大于零。")
        if max_file_change_bytes <= 0:
            raise ValueError("文件变更摘要缓存字节上限必须大于零。")
        self._fence = fence
        self._event_emitter = event_emitter
        self._warning_emitter = warning_emitter
        self._trusted_root_resolver = trusted_root_resolver
        self._max_file_change_items = max_file_change_items
        self._max_file_change_bytes = max_file_change_bytes
        self._pending_approvals: dict[UUID, PendingAgentApproval] = {}
        self._file_change_items: OrderedDict[tuple[str, str, str], AppServerDiffItem] = (
            OrderedDict()
        )
        self._file_change_item_sizes: dict[tuple[str, str, str], int] = {}
        self._file_change_total_bytes = 0

    @property
    def has_pending(self) -> bool:
        return bool(self._pending_approvals)

    @property
    def pending_approvals(self) -> Mapping[UUID, PendingAgentApproval]:
        return self._pending_approvals

    @property
    def cached_file_change_count(self) -> int:
        return len(self._file_change_items)

    @property
    def cached_file_change_bytes(self) -> int:
        return self._file_change_total_bytes

    def clear_all_caches(self) -> None:
        """清空进程内文件变更摘要缓存。"""

        self._file_change_items.clear()
        self._file_change_item_sizes.clear()
        self._file_change_total_bytes = 0

    def _referenced_file_change_keys(self) -> set[tuple[str, str, str]]:
        return {
            (pending.thread_id, pending.turn_id, pending.item_id)
            for pending in self._pending_approvals.values()
        }

    def _remove_file_change_key(self, key: tuple[str, str, str]) -> None:
        removed = self._file_change_items.pop(key, None)
        if removed is not None:
            self._file_change_total_bytes = max(
                0,
                self._file_change_total_bytes - self._file_change_item_sizes.pop(key, 0),
            )

    def _store_file_change_item(
        self,
        key: tuple[str, str, str],
        item: AppServerDiffItem,
    ) -> None:
        """写入有界缓存；超 512 条或 16 MiB 时优先保留待决审批引用项，淘汰最早无引用项。"""

        encoded_size = len(item.model_dump_json().encode("utf-8"))
        if key in self._file_change_items:
            previous_size = self._file_change_item_sizes.pop(key, 0)
            self._file_change_total_bytes = max(0, self._file_change_total_bytes - previous_size)
            self._file_change_items[key] = item
            self._file_change_items.move_to_end(key)
        else:
            self._file_change_items[key] = item
        self._file_change_item_sizes[key] = encoded_size
        self._file_change_total_bytes += encoded_size

        referenced = self._referenced_file_change_keys()
        while (
            len(self._file_change_items) > self._max_file_change_items
            or self._file_change_total_bytes > self._max_file_change_bytes
        ):
            victim_key: tuple[str, str, str] | None = None
            for candidate_key in self._file_change_items:
                if candidate_key not in referenced:
                    victim_key = candidate_key
                    break
            if victim_key is None:
                victim_key = next(iter(self._file_change_items))
            self._remove_file_change_key(victim_key)

    def clear_file_change_items_for_turn(self, thread_id: str, turn_id: str) -> None:
        for key in tuple(self._file_change_items):
            if key[:2] == (thread_id, turn_id):
                self._remove_file_change_key(key)

    async def accept_server_request(
        self,
        request_id: JsonRpcId,
        method: str,
        params: JsonValue,
        *,
        client: AppServerApprovalClientPort,
        source_instance_id: str,
    ) -> None:
        """核对产生该请求的 App Server 代次后打开待决审批。"""

        if not self._fence.accepts_app_server_event(source_instance_id):
            return
        try:
            await self._open_app_server_approval(
                request_id,
                method,
                params,
                client=client,
                source_instance_id=source_instance_id,
            )
        except (ValidationError, CodexConnectionFrameTooLargeError):
            for identity, pending in tuple(self._pending_approvals.items()):
                if (
                    pending.request_id == request_id
                    and pending.app_server_instance_id == source_instance_id
                ):
                    self._pending_approvals.pop(identity, None)
            if self._fence.accepts_app_server_event(source_instance_id):
                await client.reply_error(
                    request_id,
                    code=-32602,
                    message="message_too_large: approval cannot be represented without truncating execution parameters",
                )
                await self._event_emitter(
                    AgentProtocolWarningEventDetail(
                        reason_code="message_too_large",
                        method=method,
                    ),
                    source_instance_id,
                )

    async def _open_app_server_approval(
        self,
        request_id: JsonRpcId,
        method: str,
        params: JsonValue,
        *,
        client: AppServerApprovalClientPort,
        source_instance_id: str,
    ) -> None:
        approval_kinds = {
            "item/commandExecution/requestApproval": "command",
            "item/fileChange/requestApproval": "file_change",
            "item/permissions/requestApproval": "permissions",
        }
        approval_kind = approval_kinds.get(method)
        if approval_kind is None or not isinstance(params, Mapping):
            await client.reply_error(
                request_id,
                code=-32601,
                message="Codex Remote Agent不支持该主动请求。",
            )
            return
        mapping = cast(Mapping[str, JsonValue], params)
        thread_id = mapping.get("threadId")
        turn_id = mapping.get("turnId")
        item_id = mapping.get("itemId")
        if not all(isinstance(value, str) and value for value in (thread_id, turn_id, item_id)):
            await client.reply_error(
                request_id,
                code=-32602,
                message="审批请求缺少稳定定位字段。",
            )
            return
        approval_id = uuid5(NAMESPACE_URL, f"{source_instance_id}:{request_id}:{method}")
        expires_at = datetime.now(UTC) + timedelta(minutes=5)
        canonical = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        payload_digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        reason = mapping.get("reason")
        risk_level: Literal["normal", "high"] = (
            "high"
            if approval_kind == "permissions"
            or mapping.get("networkApprovalContext") is not None
            or mapping.get("grantRoot") is not None
            else "normal"
        )
        display = self.build_approval_display(
            mapping=mapping,
            approval_kind=approval_kind,
            risk_level=risk_level,
            reason=reason,
        )
        file_change_digest = (
            self._file_change_digest(
                thread_id=cast(str, thread_id),
                turn_id=cast(str, turn_id),
                item_id=cast(str, item_id),
            )
            if approval_kind == "file_change"
            else None
        )
        proposed_execpolicy_amendment = self.read_execpolicy_amendment(mapping)
        proposed_network_policy_amendments = self.read_network_policy_amendments(mapping)
        pending = PendingAgentApproval(
            request_id=request_id,
            approval_id=approval_id,
            method=method,
            app_server_instance_id=source_instance_id,
            approval_kind=cast(Literal["command", "file_change", "permissions"], approval_kind),
            thread_id=cast(str, thread_id),
            turn_id=cast(str, turn_id),
            item_id=cast(str, item_id),
            payload_digest=payload_digest,
            display=display,
            expires_at=expires_at,
            requested_permissions=(
                mapping.get("permissions") if approval_kind == "permissions" else None
            ),
            proposed_execpolicy_amendment=proposed_execpolicy_amendment,
            proposed_network_policy_amendments=proposed_network_policy_amendments,
            file_change_digest=file_change_digest,
            version=1,
        )
        self._pending_approvals[approval_id] = pending
        await self._event_emitter(
            AgentApprovalOpenedEventDetail(approval=self.to_v2_pending_approval(pending)),
            source_instance_id,
        )

    async def handle_server_request_resolved(
        self,
        params: JsonValue,
        *,
        method: str,
        source_instance_id: str,
    ) -> None:
        """处理 serverRequest/resolved 通知并按代次收口对应待决审批。"""

        if not self._fence.accepts_app_server_event(source_instance_id):
            return
        if not isinstance(params, Mapping):
            await self._warning_emitter(
                AppServerProtocolWarning(
                    "App Server审批收束通知缺少结构化定位字段。",
                    reason_code="malformed_payload",
                    method=method,
                ),
                source_instance_id,
            )
            return
        resolved_thread_id = params.get("threadId")
        resolved_request_id = params.get("requestId")
        if not isinstance(resolved_thread_id, str) or not isinstance(
            resolved_request_id,
            (str, int),
        ):
            await self._warning_emitter(
                AppServerProtocolWarning(
                    "App Server审批收束通知缺少稳定定位字段。",
                    reason_code="malformed_payload",
                    method=method,
                ),
                source_instance_id,
            )
            return
        for pending in tuple(self._pending_approvals.values()):
            if (
                pending.app_server_instance_id == source_instance_id
                and pending.thread_id == resolved_thread_id
                and pending.request_id == resolved_request_id
            ):
                await self.close_pending_approval(
                    pending,
                    "resolved",
                    source_instance_id=source_instance_id,
                )

    async def record_file_change_item(
        self,
        detail: AppServerItemChangedDetail,
        *,
        source_instance_id: str,
    ) -> None:
        """记录有界 fileChange item 并在提议变化时递增待决审批版本。"""

        if not self._fence.accepts_app_server_event(source_instance_id):
            return
        if not isinstance(detail.item, AppServerDiffItem) or detail.turn_id is None:
            return
        self._store_file_change_item(
            (detail.thread_id, detail.turn_id, detail.item.item_id),
            detail.item,
        )
        await self._refresh_pending_file_change_approval(
            detail,
            source_instance_id=source_instance_id,
        )

    async def _refresh_pending_file_change_approval(
        self,
        detail: AppServerItemChangedDetail,
        *,
        source_instance_id: str,
    ) -> None:
        if not isinstance(detail.item, AppServerDiffItem) or detail.turn_id is None:
            return
        for pending in tuple(self._pending_approvals.values()):
            if (
                not self._fence.accepts_app_server_event(source_instance_id)
                or self._pending_approvals.get(pending.approval_id) is not pending
                or pending.app_server_instance_id != source_instance_id
                or pending.approval_kind != "file_change"
                or pending.thread_id != detail.thread_id
                or pending.turn_id != detail.turn_id
                or pending.item_id != detail.item.item_id
            ):
                continue
            latest_digest = self._file_change_digest(
                thread_id=pending.thread_id,
                turn_id=pending.turn_id,
                item_id=pending.item_id,
            )
            if latest_digest == pending.file_change_digest:
                continue
            changes = self.build_file_changes_from_item(detail.item)
            display = pending.display.model_copy(
                update={
                    "file_changes": changes,
                    "file_scope": tuple(change.path for change in changes),
                    "allowed_actions": self.allowed_approval_actions(
                        approval_kind="file_change",
                        mapping={},
                        file_review_available=bool(changes),
                    ),
                }
            )
            updated = dataclass_replace(
                pending,
                display=display,
                file_change_digest=latest_digest,
                version=pending.version + 1,
            )
            self._pending_approvals[pending.approval_id] = updated
            await self._event_emitter(
                AgentApprovalOpenedEventDetail(approval=self.to_v2_pending_approval(updated)),
                source_instance_id,
            )

    async def handle_turn_terminal(
        self,
        *,
        thread_id: str,
        turn_id: str,
        source_instance_id: str,
    ) -> None:
        """回合进入终态时统一清理该轮缓存并关闭所有残留待决审批。"""

        if not self._fence.accepts_app_server_event(source_instance_id):
            return
        self.clear_file_change_items_for_turn(thread_id, turn_id)
        for pending in tuple(self._pending_approvals.values()):
            if (
                pending.app_server_instance_id == source_instance_id
                and pending.thread_id == thread_id
                and pending.turn_id == turn_id
            ):
                await self.close_pending_approval(
                    pending,
                    "turn_ended",
                    source_instance_id=source_instance_id,
                )

    async def expire_overdue(self, *, now: datetime | None = None) -> None:
        """收口所有已到期的待决审批。"""

        reference_now = now or datetime.now(UTC)
        for pending in tuple(self._pending_approvals.values()):
            if pending.expires_at <= reference_now:
                await self.close_pending_approval(
                    pending,
                    "expired",
                    source_instance_id=pending.app_server_instance_id,
                )

    async def close_all_for_instance_replacement(self) -> None:
        """在 App Server 换代或租约切走时统一收口旧代次审批并清空缓存。"""

        for pending in tuple(self._pending_approvals.values()):
            await self.close_pending_approval(
                pending,
                "instance_replaced",
                source_instance_id=pending.app_server_instance_id,
                allow_stale_instance=True,
            )
        self.clear_all_caches()

    async def close_pending_approval(
        self,
        pending: PendingAgentApproval,
        reason: Literal["resolved", "expired", "turn_ended", "instance_replaced"],
        *,
        source_instance_id: str,
        allow_stale_instance: bool = False,
    ) -> None:
        if not allow_stale_instance and not self._fence.accepts_app_server_event(
            source_instance_id
        ):
            return
        if (
            pending.app_server_instance_id != source_instance_id
            or self._pending_approvals.get(pending.approval_id) is not pending
        ):
            return
        self._pending_approvals.pop(pending.approval_id)
        cache_key = (pending.thread_id, pending.turn_id, pending.item_id)
        if cache_key not in self._referenced_file_change_keys():
            self._remove_file_change_key(cache_key)
        await self._event_emitter(
            AgentApprovalResolvedEventDetail(
                approval_id=pending.approval_id,
                thread_id=pending.thread_id,
                turn_id=pending.turn_id,
                reason=reason,
            ),
            source_instance_id,
        )

    async def reply_approval(
        self,
        command: CodexAgentCommand,
        *,
        client: AppServerApprovalClientPort,
        current_instance_id: str,
    ) -> JsonValue:
        """校验代次、版本号与文件摘要后向当前 App Server 回复用户审批决定。"""

        approval_value = command.params.get("approvalId")
        decision = command.params.get("decision")
        approval_version = command.params.get("approvalVersion")
        if (
            not isinstance(approval_value, str)
            or not isinstance(decision, str)
            or not isinstance(approval_version, int)
            or isinstance(approval_version, bool)
        ):
            raise ValueError("审批决定缺少approvalId或decision。")
        try:
            parsed_decision = CodexApprovalDecision(decision)
        except ValueError as exc:
            raise ValueError("审批决定不受支持。") from exc
        approval_id = UUID(approval_value)
        pending = self._pending_approvals.get(approval_id)
        if pending is None:
            raise ValueError("审批RPC关联不存在或已失效。")
        if pending.expires_at <= datetime.now(UTC):
            await self.close_pending_approval(
                pending,
                "expired",
                source_instance_id=current_instance_id,
            )
            raise ValueError("审批已经过期。")
        if (
            pending.app_server_instance_id != current_instance_id
            or not self._fence.accepts_app_server_event(current_instance_id)
        ):
            raise ValueError("审批所属App Server代次已经失效。")
        if approval_version != pending.version:
            raise ValueError("审批对应的文件提议已经变更，请重新读取后处理。")
        if parsed_decision not in pending.display.allowed_actions:
            raise ValueError("审批决定不在该官方请求的允许动作内。")
        if (
            pending.file_change_digest is not None
            and parsed_decision
            in {CodexApprovalDecision.ACCEPT, CodexApprovalDecision.ACCEPT_FOR_SESSION}
            and pending.file_change_digest
            != self._file_change_digest(
                thread_id=pending.thread_id,
                turn_id=pending.turn_id,
                item_id=pending.item_id,
            )
        ):
            raise ValueError("审批对应的文件提议已经变更，请重新读取后处理。")
        response: dict[str, JsonValue]
        if pending.method == "item/permissions/requestApproval":
            response = {
                "permissions": (
                    pending.requested_permissions
                    if parsed_decision
                    in {
                        CodexApprovalDecision.ACCEPT,
                        CodexApprovalDecision.ACCEPT_FOR_SESSION,
                    }
                    and isinstance(pending.requested_permissions, Mapping)
                    else {}
                ),
                "scope": (
                    "session"
                    if parsed_decision is CodexApprovalDecision.ACCEPT_FOR_SESSION
                    else "turn"
                ),
            }
        elif parsed_decision is CodexApprovalDecision.ACCEPT_WITH_EXECPOLICY_AMENDMENT:
            response = {
                "decision": {
                    "acceptWithExecpolicyAmendment": {
                        "execpolicy_amendment": list(pending.proposed_execpolicy_amendment),
                    }
                }
            }
        elif parsed_decision is CodexApprovalDecision.APPLY_NETWORK_POLICY_AMENDMENT:
            response = {
                "decision": {
                    "applyNetworkPolicyAmendment": {
                        "network_policy_amendment": pending.proposed_network_policy_amendments[0],
                    }
                }
            }
        else:
            response = {"decision": parsed_decision.value}
        await client.reply(pending.request_id, response)
        if (
            not self._fence.accepts_app_server_event(current_instance_id)
            or self._pending_approvals.get(approval_id) is not pending
        ):
            return {"approvalId": approval_value, "state": "applied"}
        self._pending_approvals.pop(approval_id, None)
        cache_key = (pending.thread_id, pending.turn_id, pending.item_id)
        if cache_key not in self._referenced_file_change_keys():
            self._remove_file_change_key(cache_key)
        return {"approvalId": approval_value, "state": "applied"}

    def build_pending_snapshots(self) -> tuple[AgentPendingApprovalSnapshot, ...]:
        now = datetime.now(UTC)
        return tuple(
            self.to_v2_pending_approval(item)
            for item in self._pending_approvals.values()
            if item.expires_at > now
        )

    @staticmethod
    def to_v2_pending_approval(pending: PendingAgentApproval) -> AgentPendingApprovalSnapshot:
        return AgentPendingApprovalSnapshot(
            approval_id=pending.approval_id,
            app_server_instance_id=UUID(pending.app_server_instance_id),
            approval_kind=pending.approval_kind,
            thread_id=pending.thread_id,
            turn_id=pending.turn_id,
            item_id=pending.item_id,
            payload_digest=pending.payload_digest,
            version=pending.version,
            expires_at=pending.expires_at,
            display=pending.display,
        )

    def build_approval_display(
        self,
        *,
        mapping: Mapping[str, JsonValue],
        approval_kind: str,
        risk_level: Literal["normal", "high"],
        reason: JsonValue | None,
    ) -> AgentApprovalDisplaySummary:
        """从官方字段生成结构化、工作区相对的展示摘要。"""

        cwd = mapping.get("cwd")
        grant_root = mapping.get("grantRoot")
        workspace_name = self.path_name(cwd)
        raw_file_changes = mapping.get("fileChanges")
        file_changes = (
            self.build_file_changes(raw_file_changes, cwd)
            if approval_kind != "file_change" or isinstance(raw_file_changes, Mapping)
            else ()
        )
        if approval_kind == "file_change":
            thread_id = mapping.get("threadId")
            turn_id = mapping.get("turnId")
            item_id = mapping.get("itemId")
            if all(isinstance(value, str) and value for value in (thread_id, turn_id, item_id)):
                cached = self._file_change_items.get(
                    (cast(str, thread_id), cast(str, turn_id), cast(str, item_id))
                )
                if cached is not None:
                    file_changes = self.build_file_changes_from_item(cached)
                if self._trusted_root_resolver is not None:
                    root = self._trusted_root_resolver(cast(str, thread_id))
                    workspace_name = root.name if root is not None else None
        relative_grant_root = self.relative_path(grant_root, cwd)
        file_scope = tuple(
            dict.fromkeys(
                [
                    *(change.path for change in file_changes),
                    *([relative_grant_root] if relative_grant_root is not None else []),
                ]
            )
        )
        permissions = mapping.get("permissions")
        permission_names = (
            tuple(str(key) for key, value in permissions.items() if value is not None)
            if isinstance(permissions, Mapping)
            else ()
        )
        command = mapping.get("command")
        display_command = command if isinstance(command, str) and command else None
        command_actions = self.build_command_actions(mapping.get("commandActions"), cwd)
        command_summary = (
            " | ".join(action.command for action in command_actions)[:256]
            if command_actions
            else display_command[:256]
            if display_command is not None
            else "需要执行本机命令"
            if approval_kind == "command"
            else None
        )
        read_only = bool(command_actions) and all(
            action.action_type in {"read", "listFiles", "search"} for action in command_actions
        )
        network_requested = mapping.get("networkApprovalContext") is not None or (
            isinstance(permissions, Mapping) and permissions.get("network") is not None
        )
        allowed_actions = self.allowed_approval_actions(
            approval_kind=approval_kind,
            mapping=mapping,
            file_review_available=bool(file_changes),
        )
        risk_reason = (
            "network_access"
            if network_requested
            else "extra_workspace_root"
            if grant_root is not None
            else "permission_elevation"
            if approval_kind == "permissions"
            else None
        )
        return AgentApprovalDisplaySummary(
            title=(
                "命令审批"
                if approval_kind == "command"
                else "文件变更审批"
                if approval_kind == "file_change"
                else "额外权限审批"
            ),
            reason=str(reason)[:256] if reason is not None else "Codex请求继续执行。",
            workspace_name=workspace_name,
            risk_level=CodexApprovalRiskLevel(risk_level),
            command_summary=command_summary,
            command=display_command,
            command_actions=command_actions,
            working_directory="." if isinstance(cwd, str) and cwd else None,
            read_only=read_only,
            file_scope=file_scope,
            file_changes=file_changes,
            permission_names=permission_names,
            network_requested=network_requested,
            extra_root_requested=grant_root is not None,
            risk_reason=risk_reason,
            allowed_actions=allowed_actions,
        )

    @staticmethod
    def read_execpolicy_amendment(
        mapping: Mapping[str, JsonValue],
    ) -> tuple[str, ...]:
        value = mapping.get("proposedExecpolicyAmendment")
        if not isinstance(value, list):
            return ()
        if len(value) > 64 or any(
            not isinstance(item, str) or not item or len(item) > 1024 for item in value
        ):
            raise CodexConnectionFrameTooLargeError("审批命令策略超过表示容量。")
        return tuple(item for item in value if isinstance(item, str))

    @staticmethod
    def read_network_policy_amendments(
        mapping: Mapping[str, JsonValue],
    ) -> tuple[dict[str, JsonValue], ...]:
        value = mapping.get("proposedNetworkPolicyAmendments")
        if not isinstance(value, list):
            return ()
        proposals: list[dict[str, JsonValue]] = []
        if len(value) > 16:
            raise CodexConnectionFrameTooLargeError("审批网络策略超过表示容量。")
        for item in value:
            if not isinstance(item, Mapping):
                continue
            action = item.get("action")
            host = item.get("host")
            if action not in {"allow", "deny"} or not isinstance(host, str) or not host:
                continue
            if len(host) > 256:
                raise CodexConnectionFrameTooLargeError("审批网络主机超过表示容量。")
            proposals.append({"action": action, "host": host})
        return tuple(proposals)

    @classmethod
    def allowed_approval_actions(
        cls,
        *,
        approval_kind: str,
        mapping: Mapping[str, JsonValue],
        file_review_available: bool = True,
    ) -> tuple[CodexApprovalDecision, ...]:
        actions = [CodexApprovalDecision.ACCEPT, CodexApprovalDecision.ACCEPT_FOR_SESSION]
        if approval_kind == "command":
            if cls.read_execpolicy_amendment(mapping):
                actions.append(CodexApprovalDecision.ACCEPT_WITH_EXECPOLICY_AMENDMENT)
            if len(cls.read_network_policy_amendments(mapping)) == 1:
                actions.append(CodexApprovalDecision.APPLY_NETWORK_POLICY_AMENDMENT)
            actions.extend((CodexApprovalDecision.DECLINE, CodexApprovalDecision.CANCEL))
        elif approval_kind == "file_change":
            if not file_review_available:
                return (CodexApprovalDecision.DECLINE, CodexApprovalDecision.CANCEL)
            actions.extend((CodexApprovalDecision.DECLINE, CodexApprovalDecision.CANCEL))
        else:
            actions.append(CodexApprovalDecision.DECLINE)
        return tuple(actions)

    @classmethod
    def build_command_actions(
        cls,
        value: JsonValue | None,
        cwd: JsonValue | None,
    ) -> tuple[CodexApprovalCommandAction, ...]:
        if not isinstance(value, list):
            return ()
        actions: list[CodexApprovalCommandAction] = []
        for raw_action in value:
            if not isinstance(raw_action, Mapping):
                continue
            action = cast(Mapping[str, JsonValue], raw_action)
            action_type = action.get("type")
            command = action.get("command")
            if not isinstance(action_type, str) or not action_type:
                continue
            if not isinstance(command, str) or not command:
                continue
            name = action.get("name")
            query = action.get("query")
            actions.append(
                CodexApprovalCommandAction(
                    action_type=action_type[:64],
                    command=command,
                    path=cls.relative_path(action.get("path"), cwd),
                    name=name[:128] if isinstance(name, str) and name else None,
                    query=query[:256] if isinstance(query, str) and query else None,
                )
            )
        return tuple(actions)

    @classmethod
    def build_file_changes(
        cls,
        value: JsonValue | None,
        cwd: JsonValue | None,
    ) -> tuple[CodexApprovalFileChange, ...]:
        if not isinstance(value, Mapping):
            return ()
        changes: list[CodexApprovalFileChange] = []
        for raw_path, raw_change in value.items():
            if not isinstance(raw_path, str) or not raw_path:
                continue
            change = (
                cast(Mapping[str, JsonValue], raw_change)
                if isinstance(raw_change, Mapping)
                else {}
            )
            relative_path = cls.relative_path(raw_path, cwd) or cls.path_name(raw_path)
            if relative_path is None:
                continue
            change_kind = change.get("type") or change.get("kind") or "modified"
            added_lines = change.get("addedLines", change.get("added_lines"))
            deleted_lines = change.get("deletedLines", change.get("deleted_lines"))
            changes.append(
                CodexApprovalFileChange(
                    path=relative_path,
                    change_kind=str(change_kind)[:64],
                    added_lines=(
                        added_lines
                        if isinstance(added_lines, int)
                        and not isinstance(added_lines, bool)
                        and added_lines >= 0
                        else None
                    ),
                    deleted_lines=(
                        deleted_lines
                        if isinstance(deleted_lines, int)
                        and not isinstance(deleted_lines, bool)
                        and deleted_lines >= 0
                        else None
                    ),
                    sensitive=cls.is_sensitive_path(relative_path),
                )
            )
        return tuple(changes)

    @classmethod
    def build_file_changes_from_item(
        cls,
        item: AppServerDiffItem,
    ) -> tuple[CodexApprovalFileChange, ...]:
        result: list[CodexApprovalFileChange] = []
        for change in item.changes[:64]:
            result.append(
                CodexApprovalFileChange(
                    path=change.path,
                    change_kind=change.change_kind,
                    sensitive=cls.is_sensitive_path(change.path),
                    diff=change.diff[:32_768],
                    truncated=len(change.diff) > 32_768,
                )
            )
        return tuple(result)

    def _file_change_digest(self, *, thread_id: str, turn_id: str, item_id: str) -> str | None:
        item = self._file_change_items.get((thread_id, turn_id, item_id))
        if item is None:
            return None
        return hashlib.sha256(item.model_dump_json().encode("utf-8")).hexdigest()

    @staticmethod
    def relative_path(
        value: JsonValue | None,
        cwd: JsonValue | None,
    ) -> str | None:
        if not isinstance(value, str) or not value:
            return None
        candidate = PureWindowsPath(value)
        if isinstance(cwd, str) and cwd:
            root = PureWindowsPath(cwd)
            try:
                relative = candidate.relative_to(root)
            except ValueError:
                relative = None
            if relative is not None:
                normalized = str(relative)
                return normalized if normalized not in {"", "."} else "."
        name = candidate.name
        return name if name else None

    @staticmethod
    def is_sensitive_path(value: str) -> bool:
        segments = {segment.lower() for segment in PureWindowsPath(value).parts}
        return bool(segments & {".env", ".git", ".ssh", "secrets", "credentials"})

    @staticmethod
    def path_name(value: JsonValue | None) -> str | None:
        if not isinstance(value, str) or not value:
            return None
        name = PureWindowsPath(value).name
        return name[:128] if name else None
