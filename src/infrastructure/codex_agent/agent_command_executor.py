"""Agent command journal 与 App Server 调用编排。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from pydantic import JsonValue

from src.application.ports.git_worktree_port import GitWorktreePort
from src.core.codex_contract.agent_command_contract import (
    AgentCommandClaimKind,
    AgentCommandIdentity,
    AgentCommandJournalState,
    AgentCommandResultSummary,
)
from src.core.codex_contract.agent_connection_contract import AgentCommandAdmissionClosed
from src.core.codex_contract.agent_history_window_contract import (
    AgentHistoryWindowRequest,
    AgentHistoryWindowStaleError,
)
from src.core.codex_contract.agent_protocol_contract import (
    CODEX_AGENT_PROTOCOL_VERSION,
    CodexAgentCommand,
    CodexAgentCommandAck,
    CodexAgentCommandResult,
)
from src.core.codex_contract.app_server_jsonrpc_contract import (
    AppServerErrorKind,
    AppServerMessageTooLargeError,
    AppServerOverloadBudgetExceededError,
    AppServerRpcClientPort,
    AppServerRpcError,
)
from src.core.codex_contract.app_server_schema_manifest_contract import AppServerMethodName
from src.core.codex_contract.execution_root_binding_contract import (
    ExecutionRootBinding,
    RootKind,
)
from src.core.worktree_contract.worktree_contract import (
    GitWorktreeBindRequest,
    GitWorktreeCreateRequest,
    GitWorktreePolicy,
    GitWorktreeRemoveRequest,
)
from src.domain.codex.agent_command_policy import (
    AgentCommandPolicy,
    calculate_agent_request_digest,
    read_upstream_identifiers,
)
from src.infrastructure.codex_agent.agent_command_journal import (
    AGENT_COMMAND_INTERRUPTED_BEFORE_EXECUTION,
    AgentCommandJournal,
)
from src.infrastructure.codex_agent.agent_execution_root_store import (
    AgentExecutionRootStore,
)
from src.infrastructure.codex_agent.agent_thread_history_capacity_registry import (
    AgentThreadHistoryCapacityRegistry,
)
from src.infrastructure.codex_agent.agent_thread_history_reader import read_thread_history_window
from src.infrastructure.codex_agent.agent_thread_history_window_cache import (
    AgentThreadHistoryWindowCache,
    AgentThreadHistoryWindowCacheKey,
)
from src.infrastructure.codex_agent.agent_timeline_store import AgentTimelineStore
from src.infrastructure.codex_agent.agent_workspace_registry import AgentWorkspaceRegistry

logger = logging.getLogger(__name__)

AgentCommandAckSender = Callable[[CodexAgentCommandAck], Awaitable[None]]
AgentCommandResultSender = Callable[[CodexAgentCommandResult], Awaitable[None]]
AgentApprovalReplyHandler = Callable[[CodexAgentCommand], Awaitable[JsonValue]]
THREAD_TURNS_LIST_PAGE_SIZE: Final = 100
HISTORY_INVALIDATING_COMMAND_TYPES: Final = frozenset(
    {
        "thread.start",
        "thread.resume",
        "thread.name_set",
        "thread.archive",
        "thread.unarchive",
        "thread.compact",
        "turn.start",
        "turn.steer",
        "turn.interrupt",
    }
)


@dataclass(frozen=True, slots=True)
class AgentWorktreeExecutionContext:
    """单条 Agent 命令使用的受管 worktree 上下文。"""

    workspace_key: str
    worktree_id: str
    root: Path
    created: bool
    root_kind: RootKind = RootKind.WORKSPACE


class AgentCommandExecutor:
    """先持久化稳定 command id，再执行或回放 App Server 调用。"""

    def __init__(
        self,
        *,
        journal: AgentCommandJournal,
        client: AppServerRpcClientPort,
        command_policy: AgentCommandPolicy,
        ack_sender: AgentCommandAckSender,
        result_sender: AgentCommandResultSender,
        admission_check: Callable[[], None] | None = None,
        approval_reply_handler: AgentApprovalReplyHandler | None = None,
        history_capacity_registry: AgentThreadHistoryCapacityRegistry | None = None,
        history_window_cache: AgentThreadHistoryWindowCache | None = None,
        timeline_store: AgentTimelineStore | None = None,
        worktree_port: GitWorktreePort | None = None,
        execution_root_store: AgentExecutionRootStore | None = None,
        workspace_registry: AgentWorkspaceRegistry | None = None,
        workspace_settings_handler: AgentApprovalReplyHandler | None = None,
        execution_settings_resolver: Callable[[str, str, str], Awaitable[dict[str, JsonValue]]]
        | None = None,
    ) -> None:
        self._admission_check = admission_check
        self._timeline_store = timeline_store
        self._side_effect_started = False
        self._journal = journal
        self._client = client
        self._command_policy = command_policy
        self._ack_sender = ack_sender
        self._result_sender = result_sender
        self._approval_reply_handler = approval_reply_handler
        self._history_capacity_registry = history_capacity_registry
        self._history_window_cache = history_window_cache
        self._worktree_port = worktree_port
        self._execution_root_store = execution_root_store
        self._workspace_registry = workspace_registry
        self._workspace_settings_handler = workspace_settings_handler
        self._execution_settings_resolver = execution_settings_resolver

    async def execute(self, command: CodexAgentCommand) -> None:
        """生命周期取消必须收束已登记命令；网络投递不改变本地终态。"""
        self._side_effect_started = False
        self._owns_execution = False
        try:
            await self._execute(command)
        except asyncio.CancelledError:
            if not self._owns_execution:
                raise
            record = self._journal.read(str(command.command_id))
            if record is not None and record.state in {
                AgentCommandJournalState.RECEIVED,
                AgentCommandJournalState.EXECUTING,
                AgentCommandJournalState.ACCEPTED,
            }:
                summary = AgentCommandResultSummary(
                    outcome_code="execution_cancelled_unknown"
                    if self._side_effect_started
                    else "cancelled_before_start",
                    upstream_thread_id=record.result_summary.upstream_thread_id
                    if record.result_summary
                    else None,
                    upstream_turn_id=record.result_summary.upstream_turn_id
                    if record.result_summary
                    else None,
                )
                if self._side_effect_started:
                    self._journal.mark_unknown(str(command.command_id), result_summary=summary)
                else:
                    self._journal.mark_failed(str(command.command_id), result_summary=summary)
            raise

    def _require_admission(self) -> None:
        if self._admission_check is not None:
            self._admission_check()

    async def _reject_before_execution(
        self,
        command: CodexAgentCommand,
        identity: AgentCommandIdentity,
        *,
        interrupted: bool,
        reason: str,
    ) -> None:
        summary = AgentCommandResultSummary(outcome_code=reason)
        if interrupted:
            if not self._journal.reject_interrupted(identity, summary):
                current = self._journal.claim(identity).record
                await self._replay(command, current.state, current.result_summary)
                return
        else:
            self._journal.mark_failed(identity.command_id, result_summary=summary)
        await self._ack_sender(self._build_ack(command, "failed", replayed=interrupted))
        await self._send_summary_result(command, summary, outcome="failed")

    async def _execute(self, command: CodexAgentCommand) -> None:
        """登记后逐副作用核对原连接准入。"""

        self._validate_command(command)
        identity = AgentCommandIdentity(
            command_id=str(command.command_id),
            operation_id=str(command.operation_id),
            command_type=command.command_type,
            request_digest=command.request_digest,
        )
        claim = self._journal.claim(identity)
        interrupted = (
            claim.kind is AgentCommandClaimKind.REPLAY
            and claim.record.state is AgentCommandJournalState.RECEIVED
            and claim.record.result_summary is not None
            and claim.record.result_summary.outcome_code
            == AGENT_COMMAND_INTERRUPTED_BEFORE_EXECUTION
        )
        if claim.kind is AgentCommandClaimKind.REPLAY and not interrupted:
            await self._replay(command, claim.record.state, claim.record.result_summary)
            return
        if interrupted and command.deadline > datetime.now(UTC):
            self._require_admission()
            try:
                if command.command_type == "workspace.settings":
                    workspace_key = command.params.get("workspace_key")
                    if not isinstance(workspace_key, str) or self._workspace_registry is None:
                        raise ValueError("项目设置恢复缺少工作区。")
                    self._workspace_registry.resolve_root(workspace_key)
                elif command.command_type != "approval.decision":
                    self._command_policy.build_request(
                        command_type=command.command_type, params=command.params
                    )
            except (OSError, ValueError, RuntimeError):
                await self._reject_before_execution(
                    command, identity, interrupted=True, reason="command_rejected"
                )
                return
            self._require_admission()
        if command.deadline <= datetime.now(UTC):
            await self._reject_before_execution(
                command, identity, interrupted=interrupted, reason="deadline_expired"
            )
            return
        if interrupted:
            if not self._journal.reclaim_interrupted(identity):
                current = self._journal.claim(identity).record
                await self._replay(command, current.state, current.result_summary)
                return
        else:
            self._journal.mark_executing(str(command.command_id))
        self._owns_execution = True
        await self._ack_sender(self._build_ack(command, "executing", replayed=False))
        timeout_seconds = (command.deadline - datetime.now(UTC)).total_seconds()
        if timeout_seconds <= 0:
            await self._reject_before_execution(
                command, identity, interrupted=False, reason="deadline_expired"
            )
            return
        command_deadline = asyncio.get_running_loop().time() + timeout_seconds
        worktree_context: AgentWorktreeExecutionContext | None = None
        try:
            self._require_admission()
            if command.command_type == "workspace.settings":
                if self._workspace_settings_handler is None:
                    raise RuntimeError("项目设置通道未装配。")
                self._side_effect_started = True
                result = await self._workspace_settings_handler(command)
            elif command.command_type == "approval.decision":
                if self._approval_reply_handler is None:
                    raise RuntimeError("Agent审批回复处理器未装配。")
                self._side_effect_started = True
                result = await self._approval_reply_handler(command)
            else:
                worktree_context = await self._prepare_worktree(command)
                self._require_admission()
                request = self._command_policy.build_request(
                    command_type=command.command_type,
                    params=command.params,
                    cwd_override=(worktree_context.root if worktree_context is not None else None),
                )
                history_omitted = False
                if command.command_type in {"thread.start", "thread.resume", "turn.start"}:
                    if self._execution_settings_resolver is None:
                        raise RuntimeError("项目执行设置未装配，不能使用旧线程默认值。")
                    key = command.params.get("workspace_key")
                    cwd = request.params.get("cwd")
                    if not isinstance(key, str) or not isinstance(cwd, str):
                        raise ValueError("项目执行身份不完整。")
                    self._require_admission()
                    self._side_effect_started = True
                    resolved = await self._execution_settings_resolver(key, request.method, cwd)
                    if command.command_type in {"thread.start", "thread.resume", "turn.start"}:
                        sandbox = resolved.get("sandbox")
                        policy = resolved.get("sandboxPolicy")
                        if isinstance(policy, dict) and isinstance(policy.get("type"), str):
                            sandbox = {
                                "readOnly": "read-only",
                                "workspaceWrite": "workspace-write",
                                "dangerFullAccess": "danger-full-access",
                            }.get(str(policy["type"]))
                        if (
                            command.sandbox_mode is None
                            or sandbox != command.sandbox_mode.value
                            or command.approval_policy is None
                            or resolved.get("approvalPolicy") != command.approval_policy.value
                        ):
                            raise PermissionError("项目权限已变化，请刷新设置并重新确认后执行。")
                    request.params.update(resolved)
                thread_id = command.params.get("threadId")
                if (
                    command.command_type == "thread.read"
                    and isinstance(thread_id, str)
                    and self._history_capacity_registry is not None
                    and command.params.get("history_window") is None
                    and self._history_capacity_registry.should_omit(thread_id)
                ):
                    request.params["includeTurns"] = False
                    history_omitted = True
                history_cache_key = self._build_history_cache_key(command)
                history_cache_generation = (
                    self._history_window_cache.invalidation_generation
                    if (
                        history_cache_key is not None
                        and not history_omitted
                        and self._history_window_cache is not None
                    )
                    else None
                )
                cached_history = (
                    self._history_window_cache.get(history_cache_key)
                    if (
                        history_cache_key is not None
                        and not history_omitted
                        and self._history_window_cache is not None
                    )
                    else None
                )
                if cached_history is None:
                    if (
                        command.command_type == "thread.read"
                        and request.params.get("includeTurns") is True
                        and isinstance(thread_id, str)
                    ):
                        # 分页线程只通过 turns/list 取历史，thread/read 只取元数据。
                        remaining = command_deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            raise TimeoutError("thread/read分页读取超时。")
                        metadata_request = dict(request.params)
                        metadata_request["includeTurns"] = False
                        self._require_admission()
                        self._side_effect_started = True
                        metadata = await self._client.request(
                            request.method,
                            metadata_request,
                            timeout_seconds=remaining,
                            operation_id=str(command.operation_id),
                        )
                        if (
                            self._history_capacity_registry is not None
                            and isinstance(metadata, Mapping)
                            and isinstance(metadata.get("thread"), Mapping)
                        ):
                            metadata_thread = metadata["thread"]
                            assert isinstance(metadata_thread, Mapping)
                            self._history_capacity_registry.register(
                                thread_id,
                                metadata_thread.get("path"),
                            )
                        if (
                            command.params.get("history_window") is None
                            and self._history_capacity_registry is not None
                            and self._history_capacity_registry.should_omit(thread_id)
                        ):
                            result = metadata
                            history_omitted = True
                        elif command.params.get("history_window") is not None:
                            result = await read_thread_history_window(
                                self._client,
                                metadata,
                                thread_id=thread_id,
                                request=AgentHistoryWindowRequest.model_validate(
                                    command.params["history_window"]
                                ),
                                timeline_store=self._timeline_store,
                                deadline=command_deadline,
                                operation_id=str(command.operation_id),
                            )
                        else:
                            result = await self._read_thread_turn_pages(
                                metadata,
                                thread_id=thread_id,
                                deadline=command_deadline,
                                operation_id=str(command.operation_id),
                            )
                    else:
                        self._require_admission()
                        self._side_effect_started = True
                        remaining = command_deadline - asyncio.get_running_loop().time()
                        if remaining <= 0:
                            raise TimeoutError("命令准备已超过截止时间。")
                        result = await self._client.request(
                            request.method,
                            request.params,
                            timeout_seconds=remaining,
                            operation_id=str(command.operation_id),
                        )
                    if (
                        history_cache_key is not None
                        and not history_omitted
                        and self._history_window_cache is not None
                        and history_cache_generation is not None
                        and self._is_complete_history_response(result)
                    ):
                        self._history_window_cache.store_if_current_generation(
                            history_cache_key,
                            result,
                            expected_generation=history_cache_generation,
                        )
                else:
                    result = cached_history
                if history_omitted and isinstance(result, Mapping):
                    result = dict(result)
                    result["historyStatus"] = "omitted_too_large"
        except AgentCommandAdmissionClosed:
            summary = AgentCommandResultSummary(
                outcome_code="admission_lost_unknown"
                if self._side_effect_started
                else "connection_lost_before_start"
            )
            if self._side_effect_started:
                self._journal.mark_unknown(str(command.command_id), result_summary=summary)
            else:
                await self._cleanup_failed_worktree(worktree_context)
                self._journal.mark_failed(str(command.command_id), result_summary=summary)
            await self._send_summary_result(
                command, summary, outcome="unknown" if self._side_effect_started else "failed"
            )
            return
        except AgentHistoryWindowStaleError:
            summary = AgentCommandResultSummary(outcome_code="history_cursor_stale")
            self._journal.mark_failed(str(command.command_id), result_summary=summary)
            await self._ack_sender(self._build_ack(command, "failed", replayed=False))
            await self._result_sender(
                CodexAgentCommandResult(
                    command_id=command.command_id,
                    operation_id=command.operation_id,
                    outcome="failed",
                    error_code="history_cursor_stale",
                    error_message="历史版本已变化，请重新读取窗口。",
                )
            )
            return
        except AppServerRpcError as exc:
            await self._cleanup_failed_worktree(worktree_context)
            kind = AppServerErrorKind.from_error_data(exc.error.data)
            error_code = kind.value if kind is not None else str(exc.error.code)
            summary = AgentCommandResultSummary(outcome_code=f"rpc_error_{error_code}")
            self._journal.mark_failed(str(command.command_id), result_summary=summary)
            await self._ack_sender(self._build_ack(command, "failed", replayed=False))
            await self._result_sender(
                CodexAgentCommandResult(
                    command_id=command.command_id,
                    operation_id=command.operation_id,
                    outcome="failed",
                    error_code=error_code,
                    error_message=kind.description if kind is not None else exc.error.message[:512],
                )
            )
            return
        except AppServerMessageTooLargeError:
            if command.command_type != "thread.start" or not self._side_effect_started:
                await self._cleanup_failed_worktree(worktree_context)
            requested_thread_id = command.params.get("threadId")
            if (
                command.command_type == "thread.read"
                and isinstance(requested_thread_id, str)
                and requested_thread_id
                and self._history_capacity_registry is not None
            ):
                # 被 LRU 淘汰的超大线程再次触发单行或分页超限时自动重登记，后续读取直接走有界分页/省略路径。
                self._history_capacity_registry.mark_oversized(requested_thread_id)
            if command.command_type not in {"thread.list", "thread.read"}:
                summary = AgentCommandResultSummary(outcome_code="response_too_large_unknown")
                self._journal.mark_unknown(
                    str(command.command_id),
                    result_summary=summary,
                )
                await self._ack_sender(
                    self._build_ack(
                        command,
                        AgentCommandJournalState.UNKNOWN.value,
                        replayed=False,
                        recovery_required=True,
                    )
                )
                await self._result_sender(
                    CodexAgentCommandResult(
                        command_id=command.command_id,
                        operation_id=command.operation_id,
                        outcome="unknown",
                        error_code="response_too_large",
                        error_message=(
                            "App Server响应超过4 MiB，写操作结果必须按原command_id核对。"
                        ),
                    )
                )
                return
            summary = AgentCommandResultSummary(outcome_code="response_too_large")
            self._journal.mark_failed(str(command.command_id), result_summary=summary)
            await self._ack_sender(self._build_ack(command, "failed", replayed=False))
            await self._result_sender(
                CodexAgentCommandResult(
                    command_id=command.command_id,
                    operation_id=command.operation_id,
                    outcome="failed",
                    error_code="response_too_large",
                    error_message="App Server响应超过4 MiB，历史正文已省略。",
                )
            )
            return
        except (FileNotFoundError, PermissionError, RuntimeError, ValueError) as exc:
            await self._cleanup_failed_worktree(worktree_context)
            summary = AgentCommandResultSummary(outcome_code="command_rejected")
            self._journal.mark_failed(str(command.command_id), result_summary=summary)
            await self._ack_sender(self._build_ack(command, "failed", replayed=False))
            await self._result_sender(
                CodexAgentCommandResult(
                    command_id=command.command_id,
                    operation_id=command.operation_id,
                    outcome="failed",
                    error_code="command_rejected",
                    error_message=str(exc)[:512],
                )
            )
            return
        except (ConnectionError, TimeoutError) as exc:
            if command.command_type in {"thread.list", "thread.read"}:
                code = (
                    "query_overloaded"
                    if isinstance(exc, AppServerOverloadBudgetExceededError)
                    else "query_timeout"
                )
                summary = AgentCommandResultSummary(outcome_code=code)
                self._journal.mark_failed(str(command.command_id), result_summary=summary)
                await self._ack_sender(self._build_ack(command, "failed", replayed=False))
                await self._result_sender(
                    CodexAgentCommandResult(
                        command_id=command.command_id,
                        operation_id=command.operation_id,
                        outcome="failed",
                        error_code=code,
                        error_message="读取未在预算内完成，可重新查询。",
                    )
                )
                return
            # 请求可能已生效，不删除仍被执行进程使用的工作树。
            summary = AgentCommandResultSummary(outcome_code="result_unknown")
            self._journal.mark_unknown(
                str(command.command_id),
                result_summary=summary,
            )
            await self._ack_sender(
                self._build_ack(
                    command,
                    AgentCommandJournalState.UNKNOWN.value,
                    replayed=False,
                    recovery_required=True,
                )
            )
            await self._result_sender(
                CodexAgentCommandResult(
                    command_id=command.command_id,
                    operation_id=command.operation_id,
                    outcome="unknown",
                    error_code="result_unknown",
                    error_message="App Server调用结果未知，必须按原command_id核对。",
                )
            )
            return
        thread_id, turn_id = read_upstream_identifiers(result)
        target_thread = command.params.get("threadId")
        if thread_id is None and isinstance(target_thread, str) and target_thread:
            thread_id = target_thread
        if turn_id is None and isinstance(result, Mapping):
            target_turn = result.get("turnId")
            if isinstance(target_turn, str) and target_turn:
                turn_id = target_turn
        self._journal.mark_accepted(
            str(command.command_id),
            result_summary=AgentCommandResultSummary(
                outcome_code="upstream_accepted",
                upstream_thread_id=thread_id,
                upstream_turn_id=turn_id,
            ),
        )
        try:
            if (
                command.command_type in {"thread.archive", "thread.unarchive", "thread.resume"}
                and self._worktree_port is not None
                and worktree_context is not None
                and worktree_context.root_kind is RootKind.ISOLATED_WORKTREE
            ):
                await asyncio.to_thread(
                    self._worktree_port.set_archived,
                    worktree_context.workspace_key,
                    str(command.params["threadId"]),
                    command.command_type == "thread.archive",
                )
            await self._bind_created_worktree(worktree_context, thread_id)
        except (OSError, RuntimeError, ValueError):
            # 上游已经成功，不得宣称写操作失败并邀请重放；保留真实身份供核对。
            self._journal.mark_unknown(
                str(command.command_id),
                result_summary=AgentCommandResultSummary(
                    outcome_code="local_lifecycle_unconfirmed",
                    upstream_thread_id=thread_id,
                    upstream_turn_id=turn_id,
                ),
            )
            await self._ack_sender(
                self._build_ack(
                    command,
                    AgentCommandJournalState.UNKNOWN.value,
                    replayed=False,
                    recovery_required=True,
                )
            )
            await self._result_sender(
                CodexAgentCommandResult(
                    command_id=command.command_id,
                    operation_id=command.operation_id,
                    outcome="unknown",
                    result=result,
                    error_code="local_lifecycle_unconfirmed",
                    error_message="Codex 已接受操作，本机工作树收尾未确认，请核对原会话，不要重复创建。",
                )
            )
            return
        self._invalidate_history_after_success(command, thread_id)
        summary = AgentCommandResultSummary(
            outcome_code="completed",
            upstream_thread_id=thread_id,
            upstream_turn_id=turn_id,
        )
        self._journal.mark_completed(str(command.command_id), result_summary=summary)
        await self._ack_sender(self._build_ack(command, "completed", replayed=False))
        await self._result_sender(
            CodexAgentCommandResult(
                command_id=command.command_id,
                operation_id=command.operation_id,
                outcome="completed",
                result=result,
            )
        )

    async def _read_thread_turn_pages(
        self,
        metadata: JsonValue,
        *,
        thread_id: str,
        deadline: float,
        operation_id: str,
    ) -> JsonValue:
        """无窗口请求仍按页读取，限制合并后的大小。"""

        if not isinstance(metadata, Mapping):
            raise ValueError("thread/read元数据响应必须是对象。")
        thread = metadata.get("thread")
        if not isinstance(thread, Mapping):
            raise ValueError("thread/read元数据响应缺少thread。")

        cursor: str | None = None
        seen_cursors: set[str] = set()
        turns: list[JsonValue] = []
        page_count = 0
        total_bytes = 0
        while True:
            page_count += 1
            if page_count > 8:
                raise AppServerMessageTooLargeError("旧协议历史超过有界页数，需支持窗口协议。")
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("thread/turns/list分页读取超时。")
            params: dict[str, JsonValue] = {
                "threadId": thread_id,
                "itemsView": "full",
                "sortDirection": "asc",
                "limit": THREAD_TURNS_LIST_PAGE_SIZE,
            }
            if cursor is not None:
                params["cursor"] = cursor
            page = await self._client.request(
                AppServerMethodName.THREAD_TURNS_LIST.value,
                params,
                timeout_seconds=remaining,
                operation_id=operation_id,
            )
            if not isinstance(page, Mapping):
                raise ValueError("thread/turns/list响应必须是对象。")
            page_turns = page.get("data")
            if not isinstance(page_turns, list):
                raise ValueError("thread/turns/list响应缺少data数组。")
            total_bytes += len(json.dumps(page_turns, ensure_ascii=False).encode("utf-8"))
            if total_bytes > 2 * 1024 * 1024:
                raise AppServerMessageTooLargeError("旧协议历史超过字节预算。")
            turns.extend(page_turns)
            next_cursor = page.get("nextCursor")
            if next_cursor is None:
                break
            if not isinstance(next_cursor, str) or not next_cursor:
                raise ValueError("thread/turns/list响应包含无效nextCursor。")
            if next_cursor in seen_cursors:
                raise ValueError("thread/turns/list响应cursor循环。")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        merged_thread = dict(thread)
        merged_thread["turns"] = turns
        merged = dict(metadata)
        merged["thread"] = merged_thread
        return merged

    @staticmethod
    def _build_history_cache_key(
        command: CodexAgentCommand,
    ) -> AgentThreadHistoryWindowCacheKey | None:
        """只为明确请求完整历史的 thread/read 构造受限进程内缓存键。"""

        if command.command_type != "thread.read":
            return None
        workspace_key = command.params.get("workspace_key")
        thread_id = command.params.get("threadId")
        include_turns = command.params.get("includeTurns")
        if (
            not isinstance(workspace_key, str)
            or not workspace_key
            or not isinstance(thread_id, str)
            or not thread_id
            or include_turns is not True
        ):
            return None
        window = (
            AgentHistoryWindowRequest.model_validate(command.params["history_window"])
            if command.params.get("history_window") is not None
            else None
        )
        return AgentThreadHistoryWindowCacheKey(
            workspace_key=workspace_key,
            thread_id=thread_id,
            cursor=window.cursor if window else None,
            revision=window.revision if window else None,
            limit=window.limit if window else None,
        )

    @staticmethod
    def _is_complete_history_response(result: JsonValue) -> bool:
        """确认上游返回完整 turns，省略或畸形响应绝不进入正文缓存。"""

        if not isinstance(result, Mapping) or result.get("historyStatus") == "omitted_too_large":
            return False
        thread = result.get("thread")
        return isinstance(thread, Mapping) and isinstance(thread.get("turns"), list)

    def _invalidate_history_after_success(
        self,
        command: CodexAgentCommand,
        upstream_thread_id: str | None,
    ) -> None:
        """本机成功改变会话后立即失效对应完整历史，避免 TTL 内回显旧窗口。"""

        cache = self._history_window_cache
        if cache is None or command.command_type not in HISTORY_INVALIDATING_COMMAND_TYPES:
            return
        workspace_key = command.params.get("workspace_key")
        requested_thread_id = command.params.get("threadId")
        thread_id = upstream_thread_id or requested_thread_id
        if (
            isinstance(workspace_key, str)
            and workspace_key
            and isinstance(thread_id, str)
            and thread_id
        ):
            cache.invalidate(
                AgentThreadHistoryWindowCacheKey(
                    workspace_key=workspace_key,
                    thread_id=thread_id,
                )
            )

    def _validate_command(self, command: CodexAgentCommand) -> None:
        """验证协议版本及控制面提供的请求摘要。"""

        if command.expected_protocol_version != CODEX_AGENT_PROTOCOL_VERSION:
            raise ValueError("Agent命令协议版本不兼容。")
        expected_digest = calculate_agent_request_digest(
            command.command_type,
            command.params,
            sandbox_mode=(command.sandbox_mode.value if command.sandbox_mode is not None else None),
            approval_policy=(
                command.approval_policy.value if command.approval_policy is not None else None
            ),
        )
        if command.request_digest != expected_digest:
            raise ValueError("Agent命令request_digest不匹配。")

    async def _prepare_worktree(
        self,
        command: CodexAgentCommand,
    ) -> AgentWorktreeExecutionContext | None:
        port = self._worktree_port
        workspace_key = command.params.get("workspace_key")
        if not isinstance(workspace_key, str) or not workspace_key:
            return None
        registry = self._workspace_registry
        if registry is None:
            return None
        workspace_root = registry.resolve_root(workspace_key)
        if command.command_type == "thread.start":
            policy_payload = command.params.get("worktree_policy")
            if policy_payload is not None:
                policy = GitWorktreePolicy.model_validate(policy_payload)
                if policy.enabled:
                    if port is None:
                        raise RuntimeError("隔离工作树适配器未装配。")
                    creation = asyncio.create_task(
                        asyncio.to_thread(
                            port.create,
                            GitWorktreeCreateRequest(
                                workspace_key=workspace_key,
                                thread_id=str(command.command_id),
                                policy=policy,
                            ),
                        )
                    )
                    try:
                        result = await asyncio.shield(creation)
                    except asyncio.CancelledError:
                        # to_thread 不随调用方退出，待创建落盘后回收本次尚未送往上游的目录。
                        try:
                            result = await creation
                            if result.success and result.snapshot is not None:
                                await self._cleanup_failed_worktree(
                                    AgentWorktreeExecutionContext(
                                        workspace_key=workspace_key,
                                        worktree_id=result.snapshot.worktree_id,
                                        root=result.snapshot.path,
                                        created=True,
                                        root_kind=RootKind.ISOLATED_WORKTREE,
                                    )
                                )
                        except (OSError, RuntimeError, ValueError):
                            logger.warning("已取消的工作树创建未能收尾。", exc_info=True)
                        raise
                    if not result.success or result.snapshot is None:
                        raise RuntimeError(result.message or "隔离工作树创建失败。")
                    return AgentWorktreeExecutionContext(
                        workspace_key=workspace_key,
                        worktree_id=result.snapshot.worktree_id,
                        root=result.snapshot.path,
                        created=True,
                        root_kind=RootKind.ISOLATED_WORKTREE,
                    )
            return AgentWorktreeExecutionContext(
                workspace_key=workspace_key,
                worktree_id=str(command.command_id),
                root=workspace_root,
                created=False,
                root_kind=registry.resolve_root_kind(workspace_key),
            )
        thread_id = command.params.get("threadId")
        if not isinstance(thread_id, str) or not thread_id:
            return None
        store = self._execution_root_store
        if store is None:
            return AgentWorktreeExecutionContext(
                workspace_key=workspace_key,
                worktree_id=thread_id,
                root=workspace_root,
                created=False,
                root_kind=registry.resolve_root_kind(workspace_key),
            )
        binding = store.load(thread_id)
        if binding is None:
            return AgentWorktreeExecutionContext(
                workspace_key=workspace_key,
                worktree_id=thread_id,
                root=workspace_root,
                created=False,
                root_kind=registry.resolve_root_kind(workspace_key),
            )
        if binding.workspace_key != workspace_key:
            raise RuntimeError("线程执行根与当前工作区不匹配。")
        workspace_root = registry.resolve_root(workspace_key)
        try:
            selected_root = binding.execution_root.resolve(strict=True)
        except OSError as exc:
            raise RuntimeError(
                "线程执行根已失效；请在本机恢复原目录或创建新会话，不能回退到原仓库。"
            ) from exc
        if selected_root != workspace_root and not selected_root.is_relative_to(workspace_root):
            raise RuntimeError("线程执行根逃出工作区白名单。")
        extension_worktree_id = getattr(binding.extension, "worktree_id", None)
        worktree_id = extension_worktree_id if isinstance(extension_worktree_id, str) else thread_id
        return AgentWorktreeExecutionContext(
            workspace_key=workspace_key,
            worktree_id=worktree_id,
            root=selected_root,
            created=False,
            root_kind=binding.root_kind,
        )

    async def _bind_created_worktree(
        self,
        context: AgentWorktreeExecutionContext | None,
        thread_id: str | None,
    ) -> None:
        port = self._worktree_port
        store = self._execution_root_store
        if context is None:
            return
        if thread_id is None:
            await self._cleanup_failed_worktree(context)
            return
        if context.created or context.root_kind is RootKind.ISOLATED_WORKTREE:
            fallback_binding = ExecutionRootBinding.for_worktree(
                thread_id=thread_id,
                workspace_key=context.workspace_key,
                execution_root=context.root,
                worktree_id=context.worktree_id,
            )
        else:
            fallback_binding = ExecutionRootBinding.for_workspace(
                thread_id=thread_id,
                workspace_key=context.workspace_key,
                execution_root=context.root,
                root_kind=context.root_kind,
            )
        if store is not None:
            # 上游 thread/start 已返回有效 upstream_thread_id：先写入保底执行根绑定，
            # 防止后续 bind_thread 本地 I/O 异常导致孤儿会话或重投重复创建会话。
            store.save(fallback_binding)
        if context.created:
            if port is None:
                raise RuntimeError("隔离工作树适配器未装配。")
            result = await asyncio.to_thread(
                port.bind_thread,
                GitWorktreeBindRequest(
                    workspace_key=context.workspace_key,
                    worktree_id=context.worktree_id,
                    thread_id=thread_id,
                ),
            )
            if not result.success or result.snapshot is None:
                raise RuntimeError(result.message or "隔离工作树线程绑定失败。")
            if store is not None and result.snapshot.path != context.root:
                store.save(
                    ExecutionRootBinding.for_worktree(
                        thread_id=thread_id,
                        workspace_key=context.workspace_key,
                        execution_root=result.snapshot.path,
                        worktree_id=result.snapshot.worktree_id,
                    )
                )

    async def _cleanup_failed_worktree(
        self,
        context: AgentWorktreeExecutionContext | None,
    ) -> None:
        port = self._worktree_port
        if port is None or context is None or not context.created:
            return
        try:
            result = await asyncio.to_thread(
                port.remove,
                GitWorktreeRemoveRequest(
                    workspace_key=context.workspace_key,
                    worktree_id=context.worktree_id,
                    force=False,
                ),
            )
        except (OSError, RuntimeError, ValueError):
            logger.warning("预绑定工作树未清理：%s", context.worktree_id, exc_info=True)
            return
        if not result.success:
            logger.warning("预绑定工作树仍待清理：%s", context.worktree_id)

    async def _replay(
        self,
        command: CodexAgentCommand,
        state: AgentCommandJournalState,
        summary: AgentCommandResultSummary | None,
    ) -> None:
        """重复命令只回放账本状态，绝不再次调用 App Server。"""

        recovery_required = state in {
            AgentCommandJournalState.RECEIVED,
            AgentCommandJournalState.EXECUTING,
            AgentCommandJournalState.ACCEPTED,
            AgentCommandJournalState.UNKNOWN,
        }
        await self._ack_sender(
            self._build_ack(
                command,
                state.value,
                replayed=True,
                recovery_required=recovery_required,
            )
        )
        if state in {
            AgentCommandJournalState.RECEIVED,
            AgentCommandJournalState.EXECUTING,
            AgentCommandJournalState.ACCEPTED,
        }:
            return
        if recovery_required:
            await self._result_sender(
                CodexAgentCommandResult(
                    command_id=command.command_id,
                    operation_id=command.operation_id,
                    outcome="unknown",
                    error_code="reconciliation_required",
                    error_message="命令曾进入执行阶段，禁止自动重复副作用。",
                )
            )
            return
        if summary is None:
            raise RuntimeError("终态Agent命令缺少结果摘要。")
        outcome: Literal["completed", "failed"] = (
            "completed" if state == AgentCommandJournalState.COMPLETED else "failed"
        )
        await self._send_summary_result(command, summary, outcome=outcome)

    def _build_ack(
        self,
        command: CodexAgentCommand,
        state: str,
        *,
        replayed: bool,
        recovery_required: bool = False,
    ) -> CodexAgentCommandAck:
        return CodexAgentCommandAck(
            command_id=command.command_id,
            operation_id=command.operation_id,
            state=state,
            replayed=replayed,
            recovery_required=recovery_required,
        )

    async def _send_summary_result(
        self,
        command: CodexAgentCommand,
        summary: AgentCommandResultSummary,
        *,
        outcome: Literal["completed", "failed", "unknown"],
    ) -> None:
        result: dict[str, JsonValue] = {
            "outcomeCode": summary.outcome_code,
            "upstreamThreadId": summary.upstream_thread_id,
            "upstreamTurnId": summary.upstream_turn_id,
        }
        await self._result_sender(
            CodexAgentCommandResult(
                command_id=command.command_id,
                operation_id=command.operation_id,
                outcome=outcome,
                result=result,
            )
        )
