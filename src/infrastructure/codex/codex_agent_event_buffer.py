"""FastAPI 控制面接收 Agent 实时事件的有界缓冲。"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from src.core.codex_contract.agent_device_auth_contract import AgentDevicePrincipal
from src.core.codex_contract.agent_protocol_contract import CodexAgentRealtimeEvent

DEFAULT_OFFLINE_RETENTION_SECONDS: Final = 3600.0


@dataclass(frozen=True, slots=True)
class BufferedCodexAgentEvent:
    """控制面接收的 host 内递增事件。"""

    sequence: int
    event: CodexAgentRealtimeEvent
    received_at: datetime


@dataclass(frozen=True, slots=True)
class CodexAgentEventBufferSnapshot:
    """Phase 3 浏览器 hub 可消费的有界事件快照。"""

    events: list[BufferedCodexAgentEvent]
    gap_detected: bool


@dataclass(slots=True)
class _HostEventBufferSlot:
    """单台主机在当前连接代次与离线重放窗口内的完整槽位状态。"""

    events: deque[BufferedCodexAgentEvent]
    sequence: int = 0
    gap_detected: bool = False
    active_epoch: int | None = None
    disconnected_at_monotonic: float | None = None


class CodexAgentEventBuffer:
    """接收完整产品事件；溢出时显式标记 snapshot required，并在离线超期后整槽回收。"""

    def __init__(
        self,
        *,
        capacity: int,
        offline_retention_seconds: float = DEFAULT_OFFLINE_RETENTION_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity <= 0:
            raise ValueError("Agent事件缓冲容量必须大于零。")
        if offline_retention_seconds <= 0:
            raise ValueError("Agent离线事件重放保留期必须大于零。")
        self._capacity = capacity
        self._offline_retention_seconds = offline_retention_seconds
        self._clock = clock
        self._slots: dict[UUID, _HostEventBufferSlot] = {}
        self._lock = asyncio.Lock()

    async def mark_connected(self, host_id: UUID, *, connection_epoch: int) -> None:
        """记录主机新一代连接上线，清除旧离线倒计时。"""

        async with self._lock:
            self._prune_expired_locked()
            slot = self._slots.get(host_id)
            if slot is None:
                slot = _HostEventBufferSlot(
                    events=deque(maxlen=self._capacity),
                    active_epoch=connection_epoch,
                )
                self._slots[host_id] = slot
                return
            if slot.active_epoch is None or connection_epoch > slot.active_epoch:
                slot.active_epoch = connection_epoch
                slot.disconnected_at_monotonic = None

    async def mark_disconnected(
        self,
        host_id: UUID,
        *,
        connection_epoch: int | None = None,
    ) -> None:
        """在确认该代连接离线且无新一代连接接管时标记离线时刻。"""

        async with self._lock:
            self._prune_expired_locked()
            slot = self._slots.get(host_id)
            if slot is None:
                return
            if slot.active_epoch != connection_epoch:
                return
            if slot.disconnected_at_monotonic is None:
                slot.disconnected_at_monotonic = self._clock()

    async def prune_expired(self) -> int:
        """整槽回收已离线超过保留窗口且无新一代在线连接接管的主机缓冲。"""

        async with self._lock:
            return self._prune_expired_locked()

    async def publish(
        self,
        event: CodexAgentRealtimeEvent,
        principal: AgentDevicePrincipal,
        *,
        connection_epoch: int | None = None,
    ) -> bool:
        """按设备主体再次验证 host 后有界保存事件。"""

        if str(event.host_id) != principal.host_id:
            raise PermissionError("Agent事件host_id与设备凭据不匹配。")
        async with self._lock:
            self._prune_expired_locked()
            slot = self._slots.get(event.host_id)
            epoch = event.connection_epoch if connection_epoch is None else connection_epoch
            if slot is None:
                if epoch is not None:
                    # 只有握手可创建带代次的槽位，超期后的迟到写入不能复活它。
                    return False
                slot = _HostEventBufferSlot(events=deque(maxlen=self._capacity))
                self._slots[event.host_id] = slot
            if slot.active_epoch != epoch or slot.disconnected_at_monotonic is not None:
                return False
            slot.sequence += 1
            overflowed = len(slot.events) == self._capacity and not slot.gap_detected
            if overflowed:
                slot.gap_detected = True
            slot.events.append(
                BufferedCodexAgentEvent(
                    sequence=slot.sequence,
                    event=event,
                    received_at=datetime.now(UTC),
                )
            )
            return overflowed

    async def read(self, host_id: UUID) -> CodexAgentEventBufferSnapshot:
        """读取当前有界窗口，不清除活跃槽位的 gap 事实。"""

        async with self._lock:
            self._prune_expired_locked()
            slot = self._slots.get(host_id)
            if slot is None:
                return CodexAgentEventBufferSnapshot(events=[], gap_detected=False)
            return CodexAgentEventBufferSnapshot(
                events=list(slot.events),
                gap_detected=slot.gap_detected,
            )

    def _prune_expired_locked(self) -> int:
        now = self._clock()
        pruned = 0
        for host_id, slot in tuple(self._slots.items()):
            if (
                slot.disconnected_at_monotonic is not None
                and now - slot.disconnected_at_monotonic >= self._offline_retention_seconds
            ):
                del self._slots[host_id]
                pruned += 1
        return pruned
