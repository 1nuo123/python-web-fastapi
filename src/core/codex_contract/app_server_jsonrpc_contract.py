"""Codex App Server JSON-RPC 最小稳定契约。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, JsonValue

JsonRpcId: TypeAlias = int | str


class AppServerErrorKind(StrEnum):
    """需要产品保留、且不能被当作普通过载重试的上游错误。"""

    MODEL_NOT_FOUND = "modelNotFound"
    POLICY_CAPACITY_UNAVAILABLE = "policyCapacityUnavailable"
    MODEL_PROVIDER_MISMATCH = "modelProviderMismatch"
    MODEL_PROVIDER_NOT_CONFIGURED = "modelProviderNotConfigured"
    MODEL_PROVIDER_POLICY_CONFLICT = "modelProviderPolicyConflict"

    @property
    def description(self) -> str:
        return {
            self.MODEL_NOT_FOUND: "所选模型不存在或不可用，请检查模型配置。",
            self.POLICY_CAPACITY_UNAVAILABLE: "当前策略容量不可用，请检查策略或稍后重新提交。",
            self.MODEL_PROVIDER_MISMATCH: "模型提供方与当前会话不一致，请检查会话和提供方配置。",
            self.MODEL_PROVIDER_NOT_CONFIGURED: "所选模型提供方尚未配置。",
            self.MODEL_PROVIDER_POLICY_CONFLICT: "模型提供方与有效策略冲突，请检查策略配置。",
        }[self]

    @classmethod
    def from_error_data(cls, value: JsonValue) -> AppServerErrorKind | None:
        """只识别已知分类；未知或损坏的错误保留正常失败路径。"""
        if not isinstance(value, dict):
            return None
        code = value.get("codexErrorInfo")
        if isinstance(code, str) and code in {cls.MODEL_NOT_FOUND, cls.POLICY_CAPACITY_UNAVAILABLE}:
            return cls(code)
        required_fields = {
            cls.MODEL_PROVIDER_MISMATCH: ("modelProvider", "currentModelProvider"),
            cls.MODEL_PROVIDER_NOT_CONFIGURED: ("modelProvider",),
            cls.MODEL_PROVIDER_POLICY_CONFLICT: ("modelProvider", "requiredModelProvider"),
        }
        kind = value.get("type")
        if not isinstance(kind, str) or kind not in required_fields:
            return None
        if not all(isinstance(value.get(name), str) for name in required_fields[cls(kind)]):
            return None
        return cls(kind)


class AppServerJsonRpcError(BaseModel):
    """App Server 返回的 JSON-RPC 错误。"""

    model_config = ConfigDict(extra="forbid")

    code: int
    message: str
    data: JsonValue | None = None


class AppServerProtocolMessage(BaseModel):
    """按字段方向分类前的 App Server 消息。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: JsonRpcId | None = None
    method: str | None = None
    params: JsonValue | None = None
    result: JsonValue | None = None
    error: AppServerJsonRpcError | None = None
    emitted_at_ms: int | None = Field(default=None, alias="emittedAtMs", ge=0)


class AppServerRpcError(RuntimeError):
    """App Server 明确返回的 RPC 失败。"""

    def __init__(self, error: AppServerJsonRpcError) -> None:
        super().__init__(error.message)
        self.error = error


class AppServerProtocolError(ValueError):
    """App Server 输出违反 JSON-RPC 方向或结构。"""


class AppServerMessageTooLargeError(AppServerProtocolError):
    """App Server 单条 JSONL 消息超过 Agent 的固定容量边界。"""

    def __init__(self, max_line_bytes: int | str) -> None:
        if isinstance(max_line_bytes, int):
            super().__init__(f"App Server单条输出超过{max_line_bytes}字节上限。")
            self.max_line_bytes = max_line_bytes
        else:
            super().__init__(max_line_bytes)
            self.max_line_bytes = 0


class AppServerClientStoppedError(ConnectionError):
    """App Server stdout 读取循环已经停止。"""


class AppServerUnknownOutcomeError(TimeoutError):
    """mutation 已发送但 deadline 到期，结果不能安全推断。"""

    def __init__(self, method: str, operation_id: str | None) -> None:
        super().__init__(f"App Server方法{method}结果未知，禁止自动重放。")
        self.method = method
        self.operation_id = operation_id


class AppServerOverloadBudgetExceededError(TimeoutError):
    """App Server overload 有界重试预算已经耗尽。"""

    def __init__(self, method: str) -> None:
        super().__init__(f"App Server方法{method}过载重试预算已耗尽。")
        self.method = method


class AppServerLineReaderPort(Protocol):
    """App Server stdout 行读取边界。"""

    async def readline(self) -> bytes: ...


class AppServerLineWriterPort(Protocol):
    """App Server stdin 单写者边界。"""

    def write(self, data: bytes) -> None: ...

    async def drain(self) -> None: ...


class AppServerRpcClientPort(Protocol):
    """Agent 命令执行器使用的 App Server 请求边界。"""

    async def request(
        self,
        method: str,
        params: JsonValue,
        *,
        timeout_seconds: float,
        operation_id: str | None = None,
    ) -> JsonValue: ...


@dataclass(frozen=True, slots=True)
class PendingAppServerRequest:
    """待关联请求的诊断元数据。"""

    method: str
    operation_id: str | None
