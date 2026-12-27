"""浏览器初始快照和 Agent 授权变化共用实时连接状态。"""

from __future__ import annotations

import asyncio
from uuid import UUID

from pydantic import JsonValue

from src.infrastructure.codex.codex_control_runtime import CodexControlRuntime


async def load_connected_snapshot(
    runtime: CodexControlRuntime, subject_id: str
) -> tuple[list[JsonValue], list[JsonValue]]:
    hosts, workspaces = await asyncio.to_thread(runtime.load_authority_snapshot, subject_id)
    active = await runtime.active_host.reconcile(subject_id)
    by_id = {UUID(str(host["host_id"])): host for host in hosts if isinstance(host, dict)}
    present = await runtime.presence_adapter.list_present(list(by_id))
    for host_id, host in by_id.items():
        connected = host_id in present and host.get("revoked_at") is None
        host["connected"] = connected
        if host.get("status") == "online" and (not connected or host_id != active.active_host_id):
            host["status"] = "offline"
    return hosts, workspaces
