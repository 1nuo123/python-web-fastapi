"""Agent 本地 thread 历史容量有界 LRU 索引。"""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from typing import Final

DEFAULT_OVERSIZED_THREAD_LRU_CAPACITY: Final = 4_096


class AgentThreadHistoryCapacityRegistry:
    """在内存有界 LRU（默认 4,096 条）中记录超过远程单行读取上限的超大线程。"""

    def __init__(
        self,
        *,
        max_source_bytes: int,
        max_entries: int = DEFAULT_OVERSIZED_THREAD_LRU_CAPACITY,
    ) -> None:
        if max_source_bytes <= 0:
            raise ValueError("thread历史源文件上限必须大于零。")
        if max_entries <= 0:
            raise ValueError("thread历史容量索引上限必须大于零。")
        self._max_source_bytes = max_source_bytes
        self._max_entries = max_entries
        self._oversized_thread_ids: OrderedDict[str, None] = OrderedDict()

    def register(self, thread_id: str, rollout_path: object) -> None:
        """读取本地文件元数据，不保存或暴露绝对路径。"""

        if not thread_id or not isinstance(rollout_path, str) or not rollout_path:
            return
        path = Path(rollout_path)
        if not path.is_absolute():
            return
        try:
            source_bytes = path.stat().st_size
        except OSError:
            return
        if source_bytes > self._max_source_bytes:
            self.mark_oversized(thread_id)
            return
        self._oversized_thread_ids.pop(thread_id, None)

    def mark_oversized(self, thread_id: str) -> None:
        """在再次命中单行超限或窗口检查时自动（重）登记为超大线程并淘汰最久未用项。"""

        if not thread_id:
            return
        self._oversized_thread_ids[thread_id] = None
        self._oversized_thread_ids.move_to_end(thread_id)
        while len(self._oversized_thread_ids) > self._max_entries:
            self._oversized_thread_ids.popitem(last=False)

    def should_omit(self, thread_id: str) -> bool:
        """返回该 thread 是否应跳过完整历史读取并刷新其 LRU 活跃序。"""

        if thread_id not in self._oversized_thread_ids:
            return False
        self._oversized_thread_ids.move_to_end(thread_id)
        return True
