"""Agent 重连状态快照构建器。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, cast
from uuid import UUID

from pydantic import JsonValue

from src.core.codex_contract.agent_command_contract import (
    AgentCommandJournalRecord,
    AgentCommandJournalState,
    AgentCommandResultSummary,
)
from src.core.codex_contract.agent_protocol_contract import (
    AgentConversationSnapshotDetail,
    CodexAgentStateSnapshot,
    CodexAgentWorkspaceSnapshot,
)
from src.core.codex_contract.agent_protocol_v2_contract import (
    AgentPendingApprovalSnapshot,
    AgentPendingCommandSnapshot,
    AgentSnapshotOmission,
    AgentStateSnapshotV2Detail,
    AgentThreadSnapshot,
    AgentWorkspaceSnapshot,
)
from src.core.codex_contract.app_server_jsonrpc_contract import (
    AppServerMessageTooLargeError,
    AppServerRpcError,
)
from src.domain.codex.thread_title_policy import CodexThreadTitlePolicy
from src.infrastructure.codex_agent.agent_command_journal import AgentCommandJournal
from src.infrastructure.codex_agent.agent_execution_root_store import AgentExecutionRootStore
from src.infrastructure.codex_agent.agent_thread_history_capacity_registry import (
    AgentThreadHistoryCapacityRegistry,
)
from src.infrastructure.codex_agent.agent_workspace_registry import AgentWorkspaceRegistry
from src.infrastructure.codex_agent.app_server_jsonrpc_client import AppServerJsonRpcClient

THREAD_LIST_PAGE_SIZE: Final = 20
PENDING_COMMANDS_BATCH_SIZE: Final = 512
MAX_RECOVERY_BATCH_PAGES: Final = 32


class AgentSnapshotBuilder:
    """从本地白名单与 App Server 构建不含绝对路径的重连快照。"""

    def __init__(
        self,
        *,
        host_id: UUID,
        workspace_registry: AgentWorkspaceRegistry,
        client: AppServerJsonRpcClient,
        app_server_instance_id: str,
        journal: AgentCommandJournal | None = None,
        execution_root_store: AgentExecutionRootStore | None = None,
        history_capacity_registry: AgentThreadHistoryCapacityRegistry | None = None,
    ) -> None:
        self._host_id = host_id
        self._workspace_registry = workspace_registry
        self._client = client
        self._app_server_instance_id = app_server_instance_id
        self._journal = journal
        self._execution_root_store = execution_root_store
        self._history_capacity_registry = history_capacity_registry

    def lookup_pending_commands(
        self,
        *,
        command_ids: Sequence[str] | None = None,
        offset: int = 0,
        limit: int = PENDING_COMMANDS_BATCH_SIZE,
    ) -> tuple[AgentPendingCommandSnapshot, ...]:
        """当未决记录超出单页 512 条时，支持按 command_id 集合或分页偏移补查。"""

        if self._journal is None:
            return ()
        records = (
            self._journal.read_many(command_ids)
            if command_ids is not None
            else self._journal.list_recovery_records(limit=limit, offset=offset)
        )
        return tuple(self._record_to_v2_pending_command(record) for record in records)

    def _collect_recovery_records(
        self,
        *,
        command_ids: Sequence[str] | None = None,
    ) -> list[AgentCommandJournalRecord]:
        if self._journal is None:
            return []
        if command_ids is not None:
            return self._journal.read_many(command_ids)
        non_terminal_total = self._journal.count_non_terminal_recovery_records()
        if non_terminal_total <= PENDING_COMMANDS_BATCH_SIZE:
            return self._journal.list_recovery_records(
                limit=PENDING_COMMANDS_BATCH_SIZE,
                offset=0,
            )
        # 未决记录超出 512 条时按 512 批量分批提取，供 build_v2 多页连续投递。
        collected: list[AgentCommandJournalRecord] = []
        target_total = min(
            non_terminal_total,
            PENDING_COMMANDS_BATCH_SIZE * MAX_RECOVERY_BATCH_PAGES,
        )
        offset = 0
        while len(collected) < target_total:
            batch = self._journal.list_recovery_records(
                limit=PENDING_COMMANDS_BATCH_SIZE,
                offset=offset,
            )
            if not batch:
                break
            collected.extend(batch)
            if len(batch) < PENDING_COMMANDS_BATCH_SIZE:
                break
            offset += PENDING_COMMANDS_BATCH_SIZE
        return collected

    async def build(
        self,
        *,
        command_ids: Sequence[str] | None = None,
    ) -> CodexAgentStateSnapshot:
        """逐工作区查询 thread/list，并标注本地 workspace_key。"""

        workspace_snapshots: list[CodexAgentWorkspaceSnapshot] = []
        thread_snapshots: list[AgentConversationSnapshotDetail] = []
        omitted_thread_workspace_keys: list[str] = []
        for workspace in self._workspace_registry.list_workspaces():
            workspace_snapshots.append(
                CodexAgentWorkspaceSnapshot(
                    key=workspace.key,
                    display_name=workspace.display_name,
                    repo_fingerprint=self._workspace_registry.build_repo_fingerprint(workspace.key),
                    allow_write=workspace.allow_write,
                )
            )
            try:
                active_threads = await self._list_workspace_threads(
                    workspace.key,
                    archived=False,
                )
                archived_threads = await self._list_workspace_threads(
                    workspace.key,
                    archived=True,
                )
            except AppServerMessageTooLargeError:
                omitted_thread_workspace_keys.append(workspace.key)
                continue
            thread_snapshots.extend((*active_threads, *archived_threads))
        records = self._collect_recovery_records(command_ids=command_ids)
        await self._verify_interrupted_commands(records, thread_snapshots)
        return CodexAgentStateSnapshot(
            host_id=self._host_id,
            app_server_instance_id=self._app_server_instance_id,
            workspaces=workspace_snapshots,
            threads=thread_snapshots,
            omitted_thread_workspace_keys=omitted_thread_workspace_keys,
            pending_commands=[
                {
                    "command_id": record.identity.command_id,
                    "operation_id": record.identity.operation_id,
                    "command_type": record.identity.command_type,
                    "state": record.state.value,
                    "result_summary": (
                        record.result_summary.model_dump(mode="json")
                        if record.result_summary is not None
                        else None
                    ),
                }
                for record in records
            ],
            captured_at=datetime.now(UTC),
        )

    async def _verify_interrupted_commands(
        self,
        records: list[AgentCommandJournalRecord],
        threads: list[AgentConversationSnapshotDetail],
    ) -> None:
        """只在本机核验执行根和回合 ID。读不全时保留原始 unknown。"""

        index = {thread.thread_id: thread for thread in threads}
        budget_end = asyncio.get_running_loop().time() + 15.0
        evidence: dict[str, tuple[set[str], bool]] = {}
        for position, record in enumerate(records):
            summary = record.result_summary
            if (
                record.state is not AgentCommandJournalState.UNKNOWN
                or summary is None
                or not summary.upstream_thread_id
                or record.identity.command_type not in {"thread.start", "turn.start"}
            ):
                continue
            thread_id = summary.upstream_thread_id
            thread = index.get(thread_id)
            records[position] = record.model_copy(
                update={
                    "result_summary": summary.model_copy(
                        update={"outcome_code": "execution_root_unverified"}
                    )
                }
            )
            try:
                binding = (
                    self._execution_root_store.load(thread_id)
                    if self._execution_root_store is not None
                    else None
                )
                bound_root = None
                if binding is not None:
                    if thread is not None and binding.workspace_key != thread.workspace_key:
                        continue
                    workspace_root = self._workspace_registry.resolve_root(binding.workspace_key)
                    bound_root = binding.execution_root.resolve(strict=True)
                    if binding.thread_id != thread_id or not bound_root.is_relative_to(workspace_root):
                        continue
                if thread is None and record.identity.command_type == "thread.start":
                    remaining = budget_end - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        continue
                    try:
                        response = await self._client.request(
                            "thread/read",
                            {"threadId": thread_id, "includeTurns": False},
                            timeout_seconds=remaining,
                        )
                        upstream = response.get("thread") if isinstance(response, dict) else None
                        if isinstance(upstream, dict) and upstream.get("id") == thread_id:
                            cwd = upstream.get("cwd")
                            if isinstance(cwd, str) and Path(cwd).is_absolute():
                                resolved = Path(cwd).resolve(strict=True)
                                if (
                                    resolved == bound_root
                                    if bound_root is not None
                                    else any(
                                        resolved == self._workspace_registry.resolve_root(workspace.key)
                                        for workspace in self._workspace_registry.list_workspaces()
                                    )
                                ):
                                    records[position] = record.model_copy(
                                        update={
                                            "result_summary": summary.model_copy(
                                                update={"outcome_code": "upstream_thread_verified"}
                                            )
                                        }
                                    )
                    except AppServerRpcError as exc:
                        # 仅明确的结构化“不存在”可证伪。未物化、分页缺项或 RPC 失败不作推断。
                        data = exc.error.data
                        if isinstance(data, dict) and data.get("type") == "threadNotFound":
                            records[position] = record.model_copy(
                                update={
                                    "result_summary": summary.model_copy(
                                        update={"outcome_code": "upstream_thread_absent"}
                                    )
                                }
                            )
                    continue
                if thread is None and binding is None:
                    continue
                if record.identity.command_type == "thread.start":
                    code = "upstream_thread_verified"
                elif summary.upstream_turn_id:
                    # 执行根已核实。若回合列表缺页，仍允许控制面用已确认的运行态交叉核对。
                    records[position] = record
                    if thread_id not in evidence:
                        evidence[thread_id] = await self._read_turn_ids(thread_id, budget_end)
                    ids, complete = evidence[thread_id]
                    if summary.upstream_turn_id in ids:
                        code = "upstream_turn_verified"
                    elif complete:
                        code = "upstream_turn_absent"
                    else:
                        continue
                else:
                    continue
            except (OSError, ValueError, RuntimeError):
                # RPC、目录或游标不可用，不能把缺证据视为确认失败。
                evidence[thread_id] = (set(), False)
                continue
            records[position] = record.model_copy(
                update={"result_summary": summary.model_copy(update={"outcome_code": code})}
            )

    async def _read_turn_ids(self, thread_id: str, deadline: float) -> tuple[set[str], bool]:
        cursor: str | None = None
        seen: set[str] = set()
        ids: set[str] = set()
        for _ in range(MAX_RECOVERY_BATCH_PAGES):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            params: dict[str, JsonValue] = {
                "threadId": thread_id,
                "sortDirection": "desc",
                "limit": THREAD_LIST_PAGE_SIZE,
                "itemsView": "full",
            }
            if cursor:
                params["cursor"] = cursor
            page = await self._client.request(
                "thread/turns/list", params, timeout_seconds=remaining
            )
            if not isinstance(page, dict):
                break
            turns = page.get("data")
            if not isinstance(turns, list):
                break
            for turn in turns:
                if not isinstance(turn, dict):
                    return ids, False
                turn_id = turn.get("id")
                if not isinstance(turn_id, str) or not turn_id:
                    return ids, False
                ids.add(turn_id)
            following = page.get("nextCursor")
            if following is None:
                return ids, True
            if not isinstance(following, str) or not following or following in seen:
                break
            seen.add(following)
            cursor = following
        return ids, False

    async def build_v2(
        self,
        *,
        page_index: int,
        page_size: int,
        max_page_bytes: int = 4 * 1024 * 1024,
        encoded_size: Callable[[AgentStateSnapshotV2Detail], int] | None = None,
        pending_approvals: tuple[AgentPendingApprovalSnapshot, ...] = (),
        snapshot: CodexAgentStateSnapshot | None = None,
    ) -> AgentStateSnapshotV2Detail:
        """把权威快照收敛为分页强类型 v2 detail（同时分批承载超 512 条的未决命令摘要）。"""

        if page_index < 0:
            raise ValueError("Agent快照页码不得小于零。")
        if page_size <= 0:
            raise ValueError("Agent快照页容量必须大于零。")
        internal = snapshot if snapshot is not None else await self.build()
        if internal.omitted_thread_workspace_keys:
            # v2 的省略合同只有已知条数，不能把未知大小的工作区伪装成完整索引。
            raise AppServerMessageTooLargeError("工作区索引读取不完整，当前快照不能确认同步成功。")
        all_threads = tuple(self._to_v2_thread(item) for item in internal.threads)
        all_commands = tuple(
            AgentPendingCommandSnapshot(
                command_id=UUID(str(item["command_id"])),
                operation_id=UUID(str(item["operation_id"])),
                command_kind=str(item["command_type"]),
                state=self._read_v2_journal_state(str(item["state"])),
                recovery_required=str(item["state"]) == AgentCommandJournalState.UNKNOWN.value,
                result_summary=AgentCommandResultSummary.model_validate(item["result_summary"])
                if item.get("result_summary") is not None
                else None,
            )
            for item in internal.pending_commands
        )
        base = AgentStateSnapshotV2Detail(
            app_server_instance_id=UUID(internal.app_server_instance_id),
            page_index=page_index,
            continuation_token=None,
            workspaces=tuple(
                AgentWorkspaceSnapshot(
                    workspace_key=item.key,
                    display_name=item.display_name,
                    repo_fingerprint=item.repo_fingerprint,
                    default_branch=item.default_branch,
                    allow_write=item.allow_write,
                    execution_preferences=item.execution_preferences,
                )
                for item in internal.workspaces
            ),
            threads=(),
            pending_commands=(),
            pending_approvals=pending_approvals,
            omissions=(),
            captured_at=internal.captured_at,
        )

        measure = encoded_size or (lambda value: len(value.model_dump_json().encode("utf-8")))
        pages: list[
            tuple[tuple[AgentThreadSnapshot, ...], tuple[AgentPendingCommandSnapshot, ...]]
        ] = []

        def build_omissions(
            remaining_threads: int,
            remaining_commands: int,
        ) -> tuple[AgentSnapshotOmission, ...]:
            omissions: list[AgentSnapshotOmission] = []
            if remaining_threads > 0:
                omissions.append(
                    AgentSnapshotOmission(
                        section="threads",
                        omitted_count=remaining_threads,
                        reason="page_capacity",
                    )
                )
            if remaining_commands > 0:
                omissions.append(
                    AgentSnapshotOmission(
                        section="pending_commands",
                        omitted_count=remaining_commands,
                        reason="page_capacity",
                    )
                )
            return tuple(omissions)

        def page_size_bytes(
            page_threads: list[AgentThreadSnapshot],
            consumed_threads: int,
            page_commands: list[AgentPendingCommandSnapshot],
            consumed_commands: int,
        ) -> int:
            remaining_threads = len(all_threads) - consumed_threads
            remaining_commands = len(all_commands) - consumed_commands
            has_more = remaining_threads > 0 or remaining_commands > 0
            return measure(
                base.model_copy(
                    update={
                        "page_index": len(pages),
                        "threads": tuple(page_threads),
                        "pending_commands": tuple(page_commands),
                        "continuation_token": str(len(pages) + 1) if has_more else None,
                        "omissions": build_omissions(remaining_threads, remaining_commands),
                    }
                )
            )

        if page_size_bytes([], 0, [], 0) > max_page_bytes:
            raise AppServerMessageTooLargeError("快照控制状态超过消息预算，不能省略审批。")

        thread_idx = 0
        command_idx = 0
        while thread_idx < len(all_threads) or command_idx < len(all_commands) or not pages:
            cur_commands: list[AgentPendingCommandSnapshot] = []
            while (
                command_idx < len(all_commands) and len(cur_commands) < PENDING_COMMANDS_BATCH_SIZE
            ):
                next_cmd = all_commands[command_idx]
                candidate_commands = [*cur_commands, next_cmd]
                if (
                    page_size_bytes([], thread_idx, candidate_commands, command_idx + 1)
                    > max_page_bytes
                ):
                    if not cur_commands:
                        raise AppServerMessageTooLargeError("单条未决命令快照超过消息预算。")
                    break
                cur_commands.append(next_cmd)
                command_idx += 1

            cur_threads: list[AgentThreadSnapshot] = []
            while thread_idx < len(all_threads) and len(cur_threads) < page_size:
                next_thread = all_threads[thread_idx]
                candidate_threads = [*cur_threads, next_thread]
                if (
                    page_size_bytes(
                        candidate_threads,
                        thread_idx + 1,
                        cur_commands,
                        command_idx,
                    )
                    > max_page_bytes
                ):
                    if not cur_threads and not cur_commands:
                        raise AppServerMessageTooLargeError("单条会话快照超过消息预算。")
                    break
                cur_threads.append(next_thread)
                thread_idx += 1

            pages.append((tuple(cur_threads), tuple(cur_commands)))
            if thread_idx >= len(all_threads) and command_idx >= len(all_commands):
                break

        if page_index >= len(pages):
            raise ValueError("快照页码超出范围。")
        selected_threads, selected_commands = pages[page_index]
        remaining_threads = sum(len(item[0]) for item in pages[page_index + 1 :])
        remaining_commands = sum(len(item[1]) for item in pages[page_index + 1 :])
        has_more = remaining_threads > 0 or remaining_commands > 0
        return base.model_copy(
            update={
                "threads": selected_threads,
                "pending_commands": selected_commands,
                "continuation_token": str(page_index + 1) if has_more else None,
                "omissions": build_omissions(remaining_threads, remaining_commands),
            }
        )

    def _record_to_v2_pending_command(
        self,
        record: AgentCommandJournalRecord,
    ) -> AgentPendingCommandSnapshot:
        return AgentPendingCommandSnapshot(
            command_id=UUID(record.identity.command_id),
            operation_id=UUID(record.identity.operation_id),
            command_kind=record.identity.command_type,
            state=self._read_v2_journal_state(record.state.value),
            recovery_required=record.state is AgentCommandJournalState.UNKNOWN,
            result_summary=record.result_summary,
        )

    def _to_v2_thread(
        self,
        item: AgentConversationSnapshotDetail,
    ) -> AgentThreadSnapshot:
        """把内部会话索引扩展转换为同语义 v2 快照。"""

        return AgentThreadSnapshot(
            thread_id=item.thread_id,
            workspace_key=item.workspace_key,
            display_name=item.display_name,
            title_source=item.title_source,
            status=item.status,
            active_turn_id=item.active_turn_id,
            archived=item.archived,
            model_id=item.model_id,
            model_provider=item.model_provider,
            created_at=item.created_at,
            recency_at=item.recency_at,
        )

    def _read_v2_journal_state(
        self,
        value: str,
    ) -> Literal["received", "executing", "completed", "failed", "unknown"]:
        if value == AgentCommandJournalState.ACCEPTED.value:
            return "executing"
        if value in {
            AgentCommandJournalState.RECEIVED.value,
            AgentCommandJournalState.EXECUTING.value,
            AgentCommandJournalState.COMPLETED.value,
            AgentCommandJournalState.FAILED.value,
            AgentCommandJournalState.UNKNOWN.value,
        }:
            return cast(
                Literal["received", "executing", "completed", "failed", "unknown"],
                value,
            )
        return "unknown"

    async def _list_workspace_threads(
        self,
        workspace_key: str,
        *,
        archived: bool,
    ) -> list[AgentConversationSnapshotDetail]:
        """从状态库分页读取有界线程元数据，不扫描或转发历史正文。"""

        root = self._workspace_registry.resolve_root(workspace_key)
        snapshots: list[AgentConversationSnapshotDetail] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            params: dict[str, JsonValue] = {
                "cwd": str(root),
                "limit": THREAD_LIST_PAGE_SIZE,
                "useStateDbOnly": True,
                "sortKey": "recency_at",
                "sortDirection": "desc",
                "archived": archived,
            }
            if cursor is not None:
                params["cursor"] = cursor
            result = await self._client.request(
                "thread/list",
                params,
                timeout_seconds=15.0,
            )
            threads, next_cursor = self._read_thread_page(result)
            snapshots.extend(
                self._build_thread_metadata(
                    thread,
                    workspace_key,
                    archived=archived,
                )
                for thread in threads
            )
            if next_cursor is None:
                break
            if next_cursor in seen_cursors:
                raise ValueError("thread/list响应重复nextCursor。")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return snapshots

    def _build_thread_metadata(
        self,
        thread: Mapping[str, JsonValue],
        workspace_key: str,
        *,
        archived: bool,
    ) -> AgentConversationSnapshotDetail:
        """本地消费 preview 后只输出有界标题与索引字段。"""

        thread_id = thread.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise ValueError("thread/list响应线程缺少id。")
        if self._history_capacity_registry is not None:
            self._history_capacity_registry.register(thread_id, thread.get("path"))
        created_at = self._read_timestamp(thread.get("createdAt"))
        updated_at = self._read_timestamp(thread.get("updatedAt"))
        recency_at = self._read_timestamp(thread.get("recencyAt"))
        if created_at is None:
            created_at = updated_at
        if created_at is None:
            raise ValueError("thread/list响应线程缺少有效createdAt。")
        if recency_at is None:
            recency_at = updated_at or created_at
        name_value = thread.get("name")
        name = name_value if isinstance(name_value, str) else None
        preview_value = thread.get("preview")
        preview = preview_value if isinstance(preview_value, str) else None
        title = CodexThreadTitlePolicy().resolve(
            created_at=created_at,
            app_server_title=name,
            first_user_message=preview,
        )
        model_provider = thread.get("modelProvider")
        status = thread.get("status")
        if isinstance(status, str):
            normalized_status = status
        elif isinstance(status, Mapping):
            status_type = cast(Mapping[str, object], status).get("type")
            normalized_status = status_type if isinstance(status_type, str) else "unknown"
        else:
            normalized_status = "unknown"
        return AgentConversationSnapshotDetail(
            thread_id=thread_id,
            workspace_key=workspace_key,
            display_name=title.display_name,
            title_source=title.source,
            model_id=None,
            model_provider=(model_provider[:128] if isinstance(model_provider, str) else None),
            status=normalized_status,
            active_turn_id=None,
            archived=archived,
            created_at=created_at,
            recency_at=recency_at,
        )

    def _read_timestamp(self, value: JsonValue | None) -> datetime | None:
        """把 App Server 秒级时间戳收敛为 UTC 时间。"""

        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        return datetime.fromtimestamp(float(value), tz=UTC)

    def _read_thread_page(
        self,
        result: JsonValue,
    ) -> tuple[list[Mapping[str, JsonValue]], str | None]:
        """收窄 thread/list 的 data 与 nextCursor。"""

        if not isinstance(result, Mapping):
            raise ValueError("thread/list响应不是对象。")
        data = cast(Mapping[str, object], result).get("data")
        if not isinstance(data, list):
            raise ValueError("thread/list响应缺少data数组。")
        threads: list[Mapping[str, JsonValue]] = []
        for item in data:
            if not isinstance(item, Mapping):
                raise ValueError("thread/list响应包含非对象线程。")
            threads.append(cast(Mapping[str, JsonValue], item))
        next_cursor = cast(Mapping[str, object], result).get("nextCursor")
        if next_cursor is not None and not isinstance(next_cursor, str):
            raise ValueError("thread/list响应nextCursor不是字符串。")
        return threads, next_cursor
