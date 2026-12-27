"""已退役的旧版配对码与 Agent bearer 凭据轮换占位模块。

v1 配对码兑换与长周期 bearer 凭据轮换链路已全面退役，
所有设备注册与连接鉴权均走 v2 Ed25519 设备授权与一次性连接票据链路。
"""

from __future__ import annotations

from src.application.ports.codex_control_port import CodexControlPort
from src.core.codex_contract.codex_runtime_contract import CodexRuntimeSettings


class CodexPairingService:
    """保留模块边界兼容，不再签发或兑换任何旧版配对码与 bearer 凭据。"""

    def __init__(
        self,
        *,
        control_port: CodexControlPort | None = None,
        settings: CodexRuntimeSettings | None = None,
    ) -> None:
        del control_port, settings
