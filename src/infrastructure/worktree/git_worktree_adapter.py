"""Windows Git CLI worktree 适配器。"""

from __future__ import annotations

import builtins
import hashlib
import shutil
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Protocol

import portalocker

from src.core.worktree_contract.worktree_contract import (
    GitWorktreeBindRequest,
    GitWorktreeCreateRequest,
    GitWorktreeListResult,
    GitWorktreeOperationResult,
    GitWorktreeRemoveRequest,
    GitWorktreeSnapshot,
    PendingWorktreeRecord,
    WorktreeCleanupReason,
    WorktreeLifecycleState,
    WorktreeRootIndex,
    WorktreeRootIndexStorePort,
)
from src.infrastructure.codex_agent.agent_execution_root_store import (
    AgentExecutionRootStore,
    AgentWorktreeRootStore,
)
from src.infrastructure.process.windows_subprocess_launcher import (
    WindowsSubprocessLauncher,
    WindowsSubprocessLogCategory,
    WindowsSubprocessRequest,
)

WORKTREE_MARKER_FILENAME: Final = ".codex-worktree.json"
WORKTREE_LOCK_FILENAME: Final = ".codex-worktree.lock"
WORKTREE_DIRECTORY_NAME: Final = ".codex-worktrees"
WORKTREE_ID_PREFIX: Final = "thread-"
WORKTREE_ID_READABLE_LENGTH: Final = 64
WORKTREE_ID_DIGEST_LENGTH: Final = 16
WORKTREE_LOCK_TIMEOUT_SECONDS: Final = 15.0
GIT_COMMAND_TIMEOUT_SECONDS: Final = 60
GIT_ERROR_MESSAGE_LIMIT: Final = 512
GitWorktreeSnapshotList = list[GitWorktreeSnapshot]


class WorkspaceRootResolverPort(Protocol):
    """按 workspace key 返回本机已授权仓库根。"""

    def resolve_root(self, workspace_key: str, *, require_write: bool = False) -> Path: ...


class _InMemoryWorktreeRootIndexStore(WorktreeRootIndexStorePort):
    """未注入状态目录时使用的进程内受管根索引回退实现。"""

    def __init__(self) -> None:
        self._index = WorktreeRootIndex()

    def load_index(self) -> WorktreeRootIndex:
        return self._index

    def save_index(self, index: WorktreeRootIndex) -> None:
        self._index = index


class GitWorktreeAdapter:
    """在受控仓库根内执行 argv 形式 Git worktree 命令。"""

    def __init__(
        self,
        workspace_roots: WorkspaceRootResolverPort,
        launcher: WindowsSubprocessLauncher | None = None,
        *,
        root_index_store: WorktreeRootIndexStorePort | None = None,
        state_directory: Path | None = None,
    ) -> None:
        self._workspace_roots = workspace_roots
        self._launcher = launcher or WindowsSubprocessLauncher()
        self._execution_roots = (
            AgentExecutionRootStore.from_state_directory(state_directory)
            if state_directory is not None
            else None
        )
        if root_index_store is not None:
            self._root_index_store: WorktreeRootIndexStorePort = root_index_store
        elif state_directory is not None:
            self._root_index_store = AgentWorktreeRootStore.from_state_directory(state_directory)
        else:
            self._root_index_store = _InMemoryWorktreeRootIndexStore()

    def create(self, request: GitWorktreeCreateRequest) -> GitWorktreeOperationResult:
        """在仓库受管目录内创建隔离 worktree，并持久化受管根与预绑定记录。"""

        if not request.policy.enabled:
            return GitWorktreeOperationResult(
                success=False,
                message="当前工作区未启用隔离工作树。",
            )
        repository_root = self._resolve_repository_root(
            request.workspace_key,
            require_write=True,
        )
        managed_root = self._resolve_managed_root(
            repository_root,
            request.policy.managed_root,
        )
        managed_root.mkdir(parents=True, exist_ok=True)
        self._verify_disk_watermark(managed_root, request.policy.disk_watermark_percent)
        worktree_id = self._build_worktree_id(request.thread_id)
        target = self._resolve_worktree_target(managed_root, worktree_id)
        with self._repository_lock(repository_root):
            candidate_roots = self._candidate_managed_roots(
                request.workspace_key,
                repository_root,
                extra=managed_root,
            )
            for other_root in candidate_roots:
                if other_root == managed_root:
                    continue
                if self._list_snapshots(other_root):
                    return GitWorktreeOperationResult(
                        success=False,
                        message="当前工作区既有受管根下仍有未清理工作树，拒绝无迁移切换managed_root。",
                    )
            located = self._locate_worktree_locked(
                workspace_key=request.workspace_key,
                repository_root=repository_root,
                worktree_id=worktree_id,
                extra_root=managed_root,
            )
            if located is not None:
                return GitWorktreeOperationResult(
                    success=False,
                    snapshot=located[2],
                    message="同一线程的隔离工作树已经存在。",
                )
            if target.exists():
                return GitWorktreeOperationResult(
                    success=False,
                    message="目标目录已存在且缺少受信任工作树标记。",
                )
            all_snapshots = self._list_all_snapshots(candidate_roots)
            if len(all_snapshots) >= request.policy.max_active:
                return GitWorktreeOperationResult(
                    success=False,
                    message="工作树达到并发上限。",
                )
            self._run_git(
                repository_root,
                "worktree",
                "add",
                "--detach",
                str(target),
                request.policy.base_branch,
            )
            now = datetime.now(UTC)
            snapshot = GitWorktreeSnapshot(
                worktree_id=worktree_id,
                workspace_key=request.workspace_key,
                thread_id=request.thread_id,
                path=target,
                branch=request.policy.base_branch,
                state=WorktreeLifecycleState.ACTIVE,
                dirty=False,
                created_at=now,
                updated_at=now,
                retention_seconds=request.policy.retention_seconds,
                cleanup_after=None,
            )
            try:
                self._update_worktree_index(
                    workspace_key=request.workspace_key,
                    worktree_id=worktree_id,
                    managed_root=managed_root,
                    pending=PendingWorktreeRecord(
                        workspace_key=request.workspace_key,
                        managed_root=managed_root,
                        path=target,
                        created_at=now,
                    ),
                )
                self._write_marker(target, snapshot)
            except OSError:
                self._remove_git_worktree(repository_root, target, force=True)
                self._clear_removed_worktree_locked(
                    workspace_key=request.workspace_key,
                    worktree_id=worktree_id,
                    managed_root=managed_root,
                )
                raise
            return GitWorktreeOperationResult(success=True, snapshot=snapshot)

    def list(self, workspace_key: str) -> GitWorktreeListResult:
        """遍历工作区全部已登记受管根，列出带本系统 marker 的受管 worktree。"""

        repository_root = self._resolve_repository_root(workspace_key)
        candidate_roots = self._candidate_managed_roots(workspace_key, repository_root)
        snapshots = [
            item
            for item in self._list_all_snapshots(candidate_roots)
            if item.workspace_key == workspace_key
        ]
        return self._build_list_result(repository_root, snapshots)

    def remove(self, request: GitWorktreeRemoveRequest) -> GitWorktreeOperationResult:
        """按 workspace 与稳定标识跨已登记受管根精确定位并删除受管 worktree。"""

        repository_root = self._resolve_repository_root(
            request.workspace_key,
            require_write=True,
        )
        with self._repository_lock(repository_root):
            located = self._locate_worktree_locked(
                workspace_key=request.workspace_key,
                repository_root=repository_root,
                worktree_id=request.worktree_id,
            )
            if located is None:
                return GitWorktreeOperationResult(
                    success=False,
                    message="受管工作树不存在或标记不匹配。",
                )
            managed_root, _target, snapshot = located
            if snapshot.workspace_key != request.workspace_key:
                return GitWorktreeOperationResult(
                    success=False,
                    message="受管工作树不存在或标记不匹配。",
                )
            if request.require_archived and snapshot.state is WorktreeLifecycleState.ACTIVE:
                return GitWorktreeOperationResult(
                    success=False, snapshot=snapshot, message="会话仍未归档，不能清理执行目录。"
                )
            dirty_snapshot = snapshot.model_copy(
                update={"dirty": self._is_dirty(snapshot.path), "updated_at": datetime.now(UTC)}
            )
            if dirty_snapshot.dirty and not request.force:
                pending = self._mark_pending_cleanup(
                    dirty_snapshot,
                    WorktreeCleanupReason.USER_REQUEST,
                )
                return GitWorktreeOperationResult(
                    success=False,
                    snapshot=pending,
                    pending_cleanup=True,
                    message="工作树存在未提交修改，未执行自动强删。",
                )
            try:
                self._remove_git_worktree(
                    repository_root,
                    dirty_snapshot.path,
                    force=request.force,
                )
            except (OSError, RuntimeError):
                pending = self._mark_pending_cleanup(
                    dirty_snapshot,
                    WorktreeCleanupReason.USER_REQUEST,
                )
                return GitWorktreeOperationResult(
                    success=False,
                    snapshot=pending,
                    pending_cleanup=True,
                    message="工作树删除失败，已进入待清理状态。",
                )
            self._clear_removed_worktree_locked(
                workspace_key=request.workspace_key,
                worktree_id=request.worktree_id,
                managed_root=managed_root,
            )
            return GitWorktreeOperationResult(
                success=True,
                snapshot=dirty_snapshot.model_copy(
                    update={
                        "state": WorktreeLifecycleState.REMOVED,
                        "updated_at": datetime.now(UTC),
                        "cleanup_reason": WorktreeCleanupReason.USER_REQUEST,
                    }
                ),
            )

    def set_archived(self, workspace_key: str, thread_id: str, archived: bool) -> None:
        repository_root = self._resolve_repository_root(workspace_key, require_write=True)
        with self._repository_lock(repository_root):
            self._repair_pending_bindings(workspace_key, repository_root)
            candidate_roots = self._candidate_managed_roots(workspace_key, repository_root)
            for snapshot in self._list_all_snapshots(candidate_roots):
                if snapshot.workspace_key != workspace_key or snapshot.thread_id != thread_id:
                    continue
                now = datetime.now(UTC)
                self._write_marker(
                    snapshot.path,
                    snapshot.model_copy(
                        update={
                            "state": WorktreeLifecycleState.ARCHIVED
                            if archived
                            else WorktreeLifecycleState.ACTIVE,
                            "cleanup_after": now + timedelta(seconds=snapshot.retention_seconds)
                            if archived
                            else None,
                            "cleanup_reason": None,
                            "updated_at": now,
                        }
                    ),
                )
                return

    def prune(self, workspace_key: str) -> GitWorktreeListResult:
        """遍历全部已登记受管根清理过期且干净的 worktree，失败时保留 marker。"""

        repository_root = self._resolve_repository_root(workspace_key, require_write=True)
        outcomes: list[GitWorktreeSnapshot] = []
        with self._repository_lock(repository_root):
            self._repair_pending_bindings(workspace_key, repository_root)
            now = datetime.now(UTC)
            candidate_roots = self._candidate_managed_roots(workspace_key, repository_root)
            for managed_root in candidate_roots:
                for snapshot in self._list_snapshots(managed_root):
                    if (
                        snapshot.workspace_key != workspace_key
                        or snapshot.state is WorktreeLifecycleState.ACTIVE
                        or snapshot.cleanup_after is None
                        or snapshot.cleanup_after > now
                    ):
                        continue
                    refreshed = snapshot.model_copy(
                        update={"dirty": self._is_dirty(snapshot.path), "updated_at": now}
                    )
                    if refreshed.dirty:
                        outcomes.append(
                            self._mark_pending_cleanup(
                                refreshed,
                                WorktreeCleanupReason.TTL_EXPIRED,
                            )
                        )
                        continue
                    try:
                        self._remove_git_worktree(repository_root, refreshed.path, force=False)
                    except (OSError, RuntimeError):
                        outcomes.append(
                            self._mark_pending_cleanup(
                                refreshed,
                                WorktreeCleanupReason.TTL_EXPIRED,
                            )
                        )
                        continue
                    self._clear_removed_worktree_locked(
                        workspace_key=workspace_key,
                        worktree_id=refreshed.worktree_id,
                        managed_root=managed_root,
                    )
                    outcomes.append(
                        refreshed.model_copy(
                            update={
                                "state": WorktreeLifecycleState.REMOVED,
                                "cleanup_reason": WorktreeCleanupReason.TTL_EXPIRED,
                            }
                        )
                    )
        return self._build_list_result(repository_root, outcomes)

    def find_by_thread(
        self,
        workspace_key: str,
        thread_id: str,
    ) -> GitWorktreeSnapshot | None:
        """按上游 thread 跨全部已登记受管根查找仍可使用的 worktree。"""

        for snapshot in self.list(workspace_key).items:
            if snapshot.thread_id == thread_id and snapshot.state == WorktreeLifecycleState.ACTIVE:
                return snapshot
        return None

    def bind_thread(self, request: GitWorktreeBindRequest) -> GitWorktreeOperationResult:
        """将临时创建标识替换为 App Server 返回的上游 thread id，并清除 pending 记录。"""

        repository_root = self._resolve_repository_root(
            request.workspace_key,
            require_write=True,
        )
        with self._repository_lock(repository_root):
            located = self._locate_worktree_locked(
                workspace_key=request.workspace_key,
                repository_root=repository_root,
                worktree_id=request.worktree_id,
            )
            if located is None:
                return GitWorktreeOperationResult(
                    success=False,
                    message="受管工作树不存在或标记不匹配。",
                )
            managed_root, target, snapshot = located
            if snapshot.workspace_key != request.workspace_key:
                return GitWorktreeOperationResult(
                    success=False,
                    message="受管工作树不存在或标记不匹配。",
                )
            if (
                snapshot.thread_id != request.thread_id
                and self._build_worktree_id(snapshot.thread_id) != request.worktree_id
            ):
                return GitWorktreeOperationResult(success=False, message="工作树已绑定另一会话。")
            bound = snapshot.model_copy(
                update={"thread_id": request.thread_id, "updated_at": datetime.now(UTC)}
            )
            self._write_marker(target, bound)
            self._update_worktree_index(
                workspace_key=request.workspace_key,
                worktree_id=request.worktree_id,
                managed_root=managed_root,
            )
            return GitWorktreeOperationResult(success=True, snapshot=bound)

    def _candidate_managed_roots(
        self,
        workspace_key: str,
        repository_root: Path,
        *,
        extra: Path | None = None,
    ) -> builtins.list[Path]:
        """汇总该工作区全部合法已登记受管根、预绑定根与默认受管根。"""

        index = self._root_index_store.load_index()
        candidates: builtins.list[Path] = []
        seen: set[Path] = set()

        def add_candidate(raw_root: Path | None) -> None:
            try:
                resolved = self._resolve_managed_root(repository_root, raw_root)
            except PermissionError:
                return
            if resolved not in seen:
                seen.add(resolved)
                candidates.append(resolved)

        if extra is not None:
            add_candidate(extra)
        for registered_root in index.workspace_managed_roots.get(workspace_key, ()):
            add_candidate(registered_root)
        for pending in index.pending_worktrees.values():
            if pending.workspace_key == workspace_key:
                add_candidate(pending.managed_root)
        add_candidate(None)
        return candidates

    def _locate_worktree_locked(
        self,
        *,
        workspace_key: str,
        repository_root: Path,
        worktree_id: str,
        extra_root: Path | None = None,
    ) -> tuple[Path, Path, GitWorktreeSnapshot] | None:
        """优先从预绑定索引精确定位，再遍历工作区全部已登记受管根。"""

        index = self._root_index_store.load_index()
        ordered_roots: list[Path] = []
        seen_roots: set[Path] = set()
        pending = index.pending_worktrees.get(worktree_id)
        if pending is not None and pending.workspace_key == workspace_key:
            try:
                resolved_pending_root = self._resolve_managed_root(
                    repository_root, pending.managed_root
                )
                ordered_roots.append(resolved_pending_root)
                seen_roots.add(resolved_pending_root)
            except PermissionError:
                pass
        for root in self._candidate_managed_roots(
            workspace_key,
            repository_root,
            extra=extra_root,
        ):
            if root not in seen_roots:
                ordered_roots.append(root)
                seen_roots.add(root)
        for managed_root in ordered_roots:
            target = self._resolve_worktree_target(managed_root, worktree_id)
            snapshot = self._read_snapshot(target, managed_root)
            if snapshot is not None and snapshot.workspace_key == workspace_key:
                return managed_root, target, snapshot
        return None

    def _repair_pending_bindings(self, workspace_key: str, repository_root: Path) -> None:
        """上游已成功且保底绑定已落盘，按原工作树身份继续 marker 收尾。"""

        if self._execution_roots is None:
            return
        pending = self._root_index_store.load_index().pending_worktrees
        if not pending:
            return
        for binding in self._execution_roots.list_bindings():
            if binding.workspace_key != workspace_key:
                continue
            worktree_id = getattr(binding.extension, "worktree_id", None)
            if not isinstance(worktree_id, str):
                continue
            item = pending.get(worktree_id)
            if item is None or item.workspace_key != workspace_key:
                continue
            managed_root = self._resolve_managed_root(repository_root, item.managed_root)
            target = self._resolve_worktree_target(managed_root, worktree_id)
            if target != item.path or target != binding.execution_root:
                continue
            snapshot = self._read_snapshot(target, managed_root)
            if snapshot is None or snapshot.workspace_key != workspace_key:
                continue
            if snapshot.thread_id != binding.thread_id:
                if self._build_worktree_id(snapshot.thread_id) != worktree_id:
                    continue
                self._write_marker(
                    target,
                    snapshot.model_copy(
                        update={"thread_id": binding.thread_id, "updated_at": datetime.now(UTC)}
                    ),
                )
            self._update_worktree_index(
                workspace_key=workspace_key, worktree_id=worktree_id, managed_root=managed_root
            )

    def _index_lock(self) -> AbstractContextManager[None]:
        if isinstance(self._root_index_store, AgentWorktreeRootStore):
            return self._root_index_store.mutation_lock()
        return nullcontext()

    def _update_worktree_index(
        self,
        *,
        workspace_key: str,
        worktree_id: str,
        managed_root: Path,
        pending: PendingWorktreeRecord | None = None,
    ) -> None:
        with self._index_lock():
            current = self._root_index_store.load_index()
            roots = current.workspace_managed_roots.get(workspace_key, ())
            if managed_root not in roots:
                current.workspace_managed_roots[workspace_key] = (*roots, managed_root)
            existing = current.pending_worktrees.get(worktree_id)
            if existing is not None and existing.workspace_key != workspace_key:
                raise OSError("工作树标识已被另一工作区占用。")
            if pending is None:
                current.pending_worktrees.pop(worktree_id, None)
            else:
                current.pending_worktrees[worktree_id] = pending
            self._root_index_store.save_index(current)

    def _clear_removed_worktree_locked(
        self,
        *,
        workspace_key: str,
        worktree_id: str,
        managed_root: Path,
    ) -> None:
        has_remaining = bool(self._list_snapshots(managed_root))
        with self._index_lock():
            current = self._root_index_store.load_index()
            pending = current.pending_worktrees.get(worktree_id)
            if pending is not None and pending.workspace_key == workspace_key:
                current.pending_worktrees.pop(worktree_id)
            if not has_remaining and not any(
                item.workspace_key == workspace_key and item.managed_root == managed_root
                for item in current.pending_worktrees.values()
            ):
                remaining = tuple(
                    path
                    for path in current.workspace_managed_roots.get(workspace_key, ())
                    if path != managed_root
                )
                if remaining:
                    current.workspace_managed_roots[workspace_key] = remaining
                else:
                    current.workspace_managed_roots.pop(workspace_key, None)
            self._root_index_store.save_index(current)

    def _list_all_snapshots(self, managed_roots: builtins.list[Path]) -> GitWorktreeSnapshotList:
        merged: dict[Path, GitWorktreeSnapshot] = {}
        for managed_root in managed_roots:
            for snapshot in self._list_snapshots(managed_root):
                resolved_path = snapshot.path.resolve(strict=False)
                if resolved_path not in merged:
                    merged[resolved_path] = snapshot
        return sorted(merged.values(), key=lambda item: item.created_at)

    def _resolve_repository_root(
        self,
        workspace_key: str,
        *,
        require_write: bool = False,
    ) -> Path:
        root = self._workspace_roots.resolve_root(
            workspace_key,
            require_write=require_write,
        ).resolve(strict=True)
        self._run_git(root, "rev-parse", "--show-toplevel")
        return root

    def _build_list_result(
        self,
        repository_root: Path,
        snapshots: GitWorktreeSnapshotList,
    ) -> GitWorktreeListResult:
        usage = shutil.disk_usage(repository_root)
        disk_used_percent = ((usage.total - usage.free) * 100) // usage.total
        return GitWorktreeListResult(
            items=tuple(snapshots),
            active_count=sum(item.state == WorktreeLifecycleState.ACTIVE for item in snapshots),
            pending_cleanup_count=sum(
                item.state == WorktreeLifecycleState.PENDING_CLEANUP for item in snapshots
            ),
            disk_used_percent=disk_used_percent,
        )

    def _resolve_managed_root(self, repository_root: Path, configured: Path | None) -> Path:
        raw = configured
        if raw is not None and not raw.is_absolute():
            raw = repository_root / raw
        candidate = (raw or repository_root / WORKTREE_DIRECTORY_NAME).resolve()
        if candidate == repository_root or not candidate.is_relative_to(repository_root):
            raise PermissionError("worktree managed root必须位于仓库根目录内。")
        return candidate

    def _resolve_worktree_target(self, managed_root: Path, worktree_id: str) -> Path:
        if Path(worktree_id).name != worktree_id:
            raise PermissionError("worktree id不得包含路径分隔符。")
        target = (managed_root / worktree_id).resolve()
        if target.parent != managed_root or target.name != worktree_id:
            raise PermissionError("worktree目录逃出受管根目录。")
        return target

    def _build_worktree_id(self, thread_id: str) -> str:
        readable = "".join(
            character if character.isalnum() or character == "-" else "-" for character in thread_id
        ).strip("-")[:WORKTREE_ID_READABLE_LENGTH]
        digest = hashlib.sha256(thread_id.encode("utf-8")).hexdigest()[:WORKTREE_ID_DIGEST_LENGTH]
        readable_prefix = readable or "id"
        return f"{WORKTREE_ID_PREFIX}{readable_prefix}-{digest}"

    def _list_snapshots(self, managed_root: Path) -> GitWorktreeSnapshotList:
        if not managed_root.exists():
            return []
        snapshots: list[GitWorktreeSnapshot] = []
        for marker in managed_root.glob(f"*/{WORKTREE_MARKER_FILENAME}"):
            snapshot = self._read_snapshot(marker.parent, managed_root)
            if snapshot is None:
                continue
            dirty = self._is_dirty(snapshot.path)
            snapshots.append(
                snapshot.model_copy(update={"dirty": dirty, "updated_at": datetime.now(UTC)})
            )
        return sorted(snapshots, key=lambda item: item.created_at)

    def _read_snapshot(
        self,
        target: Path,
        managed_root: Path,
    ) -> GitWorktreeSnapshot | None:
        marker = target / WORKTREE_MARKER_FILENAME
        if not marker.is_file():
            return None
        try:
            snapshot = GitWorktreeSnapshot.model_validate_json(marker.read_text(encoding="utf-8"))
            snapshot_path = snapshot.path.resolve(strict=False)
            target_path = target.resolve(strict=False)
        except (OSError, ValueError):
            return None
        if (
            snapshot_path != target_path
            or target_path.parent != managed_root
            or target_path.name != snapshot.worktree_id
            or marker.is_symlink()
        ):
            return None
        return snapshot

    def _is_dirty(self, path: Path) -> bool:
        if not path.is_dir():
            return True
        try:
            result = self._run_git(path, "status", "--porcelain")
        except RuntimeError:
            return True
        relevant_lines = [
            line
            for line in result.splitlines()
            if line
            not in {
                f"?? {WORKTREE_MARKER_FILENAME}",
                f"?? {WORKTREE_MARKER_FILENAME}.tmp",
                f"?? {WORKTREE_LOCK_FILENAME}",
            }
        ]
        return bool(relevant_lines)

    def _mark_pending_cleanup(
        self,
        snapshot: GitWorktreeSnapshot,
        reason: WorktreeCleanupReason,
    ) -> GitWorktreeSnapshot:
        pending = snapshot.model_copy(
            update={
                "state": WorktreeLifecycleState.PENDING_CLEANUP,
                "cleanup_after": snapshot.cleanup_after
                or datetime.now(UTC) + timedelta(seconds=snapshot.retention_seconds),
                "cleanup_reason": reason,
                "updated_at": datetime.now(UTC),
            }
        )
        self._write_marker(snapshot.path, pending)
        return pending

    def _write_marker(self, path: Path, snapshot: GitWorktreeSnapshot) -> None:
        marker = path / WORKTREE_MARKER_FILENAME
        temporary_marker = path / f"{WORKTREE_MARKER_FILENAME}.tmp"
        temporary_marker.write_text(snapshot.model_dump_json(), encoding="utf-8")
        temporary_marker.replace(marker)

    def _remove_git_worktree(
        self,
        repository_root: Path,
        target: Path,
        *,
        force: bool,
    ) -> None:
        marker = target / WORKTREE_MARKER_FILENAME
        marker_content: str | None = None
        if marker.is_file():
            marker_content = marker.read_text(encoding="utf-8")
            marker.unlink()
        arguments = ["worktree", "remove"]
        if force:
            arguments.append("--force")
        arguments.append(str(target))
        try:
            self._run_git(repository_root, *arguments)
        except (OSError, RuntimeError):
            if marker_content is not None and target.is_dir():
                marker.write_text(marker_content, encoding="utf-8")
            raise
        if target.exists():
            try:
                target.rmdir()
            except OSError as exc:
                raise RuntimeError("Git已移除工作树，但目录仍被占用。") from exc

    def _verify_disk_watermark(self, managed_root: Path, watermark_percent: int) -> None:
        usage = shutil.disk_usage(managed_root)
        used_percent = ((usage.total - usage.free) * 100) // usage.total
        if used_percent >= watermark_percent:
            raise OSError("磁盘使用率达到工作树创建水位。")

    def _run_git(self, cwd: Path, *arguments: str) -> str:
        completed = self._launcher.run(
            WindowsSubprocessRequest(
                argv=("git", "-C", str(cwd), *arguments),
                timeout_seconds=GIT_COMMAND_TIMEOUT_SECONDS,
                log_category=WindowsSubprocessLogCategory.GIT,
            )
        )
        if completed.return_code != 0:
            raise RuntimeError(f"Git工作树操作失败：{completed.stderr[:GIT_ERROR_MESSAGE_LIMIT]}")
        return completed.stdout

    @contextmanager
    def _repository_lock(self, repository_root: Path) -> Iterator[None]:
        """使用 portalocker 内核独占锁保护仓库工作树操作，进程非正常退出后由内核自动释放。"""

        lock_path = repository_root / WORKTREE_LOCK_FILENAME
        try:
            with portalocker.Lock(
                lock_path,
                mode="a",
                timeout=WORKTREE_LOCK_TIMEOUT_SECONDS,
                flags=portalocker.LockFlags.EXCLUSIVE | portalocker.LockFlags.NON_BLOCKING,
            ):
                yield
        except portalocker.exceptions.LockException as exc:
            raise TimeoutError(
                f"仓库工作树锁获取超时（repository={repository_root.name}）。"
            ) from exc
