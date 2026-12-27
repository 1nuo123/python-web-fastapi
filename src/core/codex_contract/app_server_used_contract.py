"""产品实际使用的 App Server 分支及版本化结构证据。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.core.codex_contract.app_server_schema_manifest_contract import SHA256_HEX_PATTERN

EVALUATOR_VERSION = 2

APP_SERVER_TERMINAL_TURN_STATUSES: Final = frozenset(
    {"completed", "failed", "interrupted", "cancelled", "systemError"}
)


def is_app_server_turn_terminal(status: str | None) -> bool:
    """协议适配、Agent 生命周期与控制面投影共享的回合终态。"""
    return status in APP_SERVER_TERMINAL_TURN_STATUSES


class CodexCompatibilityState(StrEnum):
    SAVED_DATA_ONLY = "saved_data_only"
    ONLINE_READ_VERIFIED = "online_read_verified"
    CAPABILITY_DEGRADED = "capability_degraded"
    COMPATIBLE = "compatible"


class UsedContractCapabilityGroup(StrEnum):
    CORE_READ = "core_read"
    BOUNDED_CONTENT = "bounded_content"
    EXECUTION_SETTINGS = "execution_settings"
    WRITE_CORE = "write_core"
    APPROVALS = "approvals"
    NOTIFICATIONS = "notifications"
    OPTIONAL = "optional"


class _ContractValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class UsedContractPathRule(_ContractValue):
    path: str
    required: bool
    nullable_allowed: bool
    enum_values_sent: tuple[str, ...] = ()
    value_types: tuple[str, ...] = ()


class UsedContractVariant(_ContractValue):
    name: str
    discriminator_path: str
    discriminator_value: str
    required_paths: tuple[UsedContractPathRule, ...]


class UsedContractMethod(_ContractValue):
    method: str
    kind: Literal["request", "server_request", "notification"]
    capability_group: UsedContractCapabilityGroup
    capability_id: str
    effect: str
    idempotent: bool
    retry_on_overload: bool
    ordering_barrier: bool
    params_schema_file: str | None
    response_schema_file: str | None
    request_rules: tuple[UsedContractPathRule, ...]
    request_variants: tuple[UsedContractVariant, ...]
    response_rules: tuple[UsedContractPathRule, ...]


class UsedProtocolContract(_ContractValue):
    schema_version: Literal[1]
    evaluator_version: int
    contract_digest: str = Field(pattern=SHA256_HEX_PATTERN)
    previous_contract_digests: tuple[Annotated[str, Field(pattern=SHA256_HEX_PATTERN)], ...] = (
        Field(max_length=1)
    )
    baseline_codex_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    methods: tuple[UsedContractMethod, ...] = Field(min_length=1)

    def digest(self) -> str:
        payload = self.model_dump(
            mode="json", exclude={"contract_digest", "previous_contract_digests"}
        )
        data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(data.encode()).hexdigest()

    @property
    def accepted_digests(self) -> frozenset[str]:
        return frozenset((self.contract_digest, *self.previous_contract_digests))


@dataclass(frozen=True, slots=True)
class AppServerContractEvaluation:
    state: CodexCompatibilityState
    observed_codex_version: str | None
    used_contract_digest: str
    evaluator_version: int
    verified_capabilities: frozenset[str]
    allowed_commands: frozenset[str]
    bounded_content_enabled: bool
    degradation_reasons: tuple[str, ...]
    legacy_schema_digest: str | None = None


@dataclass(frozen=True, slots=True)
class CodexCommandAuthorization:
    state: CodexCompatibilityState
    allowed_commands: frozenset[str]
    reasons: tuple[str, ...]
