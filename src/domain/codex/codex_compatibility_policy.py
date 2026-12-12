"""Codex 精确版本、schema 与 capability 兼容决策。"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from src.core.codex_contract.agent_release_manifest_contract import parse_agent_release_version
from src.core.codex_contract.app_server_schema_manifest_contract import (
    SHA256_HEX_PATTERN,
    AppServerCapabilityCode,
    AppServerMethodEffect,
    AppServerMethodName,
    AppServerSchemaManifestEnvelope,
    AppServerSchemaReviewStatus,
)


class CodexCompatibilityDecision(StrEnum):
    """控制面可以采取的兼容动作。"""

    COMPATIBLE = "compatible"
    READ_ONLY = "read_only"
    UPGRADE_REQUIRED = "upgrade_required"
    BLOCKED = "blocked"


class CodexCompatibilityReason(StrEnum):
    """稳定机器可读兼容原因。"""

    SUPPORTED = "supported"
    RUNTIME_UNAVAILABLE = "runtime_unavailable"
    VERSION_NOT_SUPPORTED = "version_not_supported"
    VERSION_BELOW_MINIMUM = "version_below_minimum"
    VERSION_BLOCKED = "version_blocked"
    MANIFEST_NOT_APPROVED = "manifest_not_approved"
    AGENT_PROTOCOL_NOT_SUPPORTED = "agent_protocol_not_supported"
    UNKNOWN_SCHEMA_READ_ONLY = "unknown_schema_read_only"
    UNKNOWN_VERSION_READ_ONLY = "unknown_version_read_only"
    UNKNOWN_SCHEMA_MUTATION_BLOCKED = "unknown_schema_mutation_blocked"
    METHOD_NOT_SUPPORTED = "method_not_supported"
    CAPABILITY_MISSING = "capability_missing"


class CodexCompatibilityTuple(BaseModel):
    """一次兼容判定的精确输入。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    codex_version: str | None = Field(default=None, min_length=1, max_length=64)
    agent_protocol_version: str = Field(min_length=1, max_length=64)
    app_server_schema_digest: str | None = Field(default=None, pattern=SHA256_HEX_PATTERN)
    capabilities: frozenset[AppServerCapabilityCode]
    method: AppServerMethodName


class CodexConnectionCompatibilityTuple(BaseModel):
    """Agent hello 阶段的精确兼容输入。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    codex_version: str | None = Field(default=None, min_length=1, max_length=64)
    agent_protocol_version: str = Field(min_length=1, max_length=64)
    app_server_schema_digest: str | None = Field(default=None, pattern=SHA256_HEX_PATTERN)
    capabilities: frozenset[AppServerCapabilityCode]


class CodexCompatibilityResult(BaseModel):
    """兼容决策与稳定原因码。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: CodexCompatibilityDecision
    reason: CodexCompatibilityReason
    method_effect: AppServerMethodEffect | None = None
    required_capability: AppServerCapabilityCode | None = None


class CodexCompatibilityPolicy:
    """只依据已审核 manifest 进行 fail-closed 决策。"""

    def __init__(self, manifest: AppServerSchemaManifestEnvelope) -> None:
        self._manifest = manifest
        self._release_version = parse_agent_release_version(manifest.header.codex_version)
        self._methods = {policy.method: policy for policy in manifest.detail.method_catalog}

    def evaluate(self, compatibility: CodexCompatibilityTuple) -> CodexCompatibilityResult:
        """计算目标方法是否允许执行。"""

        connection = self.evaluate_connection(
            CodexConnectionCompatibilityTuple(
                codex_version=compatibility.codex_version,
                agent_protocol_version=compatibility.agent_protocol_version,
                app_server_schema_digest=compatibility.app_server_schema_digest,
                capabilities=compatibility.capabilities,
            )
        )
        if connection.decision != CodexCompatibilityDecision.COMPATIBLE:
            # READ_ONLY describes access to existing product data, never an
            # unreviewed upstream RPC grant, even for a method named "read".
            return connection.model_copy(update={"decision": CodexCompatibilityDecision.BLOCKED})
        method_policy = self._methods.get(compatibility.method)
        if method_policy is None:
            return CodexCompatibilityResult(
                decision=CodexCompatibilityDecision.BLOCKED,
                reason=CodexCompatibilityReason.METHOD_NOT_SUPPORTED,
            )
        required_capability = method_policy.required_capability
        if (
            required_capability is not None
            and required_capability not in compatibility.capabilities
        ):
            return CodexCompatibilityResult(
                decision=CodexCompatibilityDecision.BLOCKED,
                reason=CodexCompatibilityReason.CAPABILITY_MISSING,
                method_effect=method_policy.effect,
                required_capability=required_capability,
            )
        return CodexCompatibilityResult(
            decision=CodexCompatibilityDecision.COMPATIBLE,
            reason=CodexCompatibilityReason.SUPPORTED,
            method_effect=method_policy.effect,
            required_capability=required_capability,
        )

    def evaluate_connection(
        self,
        compatibility: CodexConnectionCompatibilityTuple,
    ) -> CodexCompatibilityResult:
        """校验 hello 的精确版本、digest、协议和 capability 子集。"""

        if compatibility.codex_version is None:
            return CodexCompatibilityResult(
                decision=CodexCompatibilityDecision.BLOCKED,
                reason=CodexCompatibilityReason.RUNTIME_UNAVAILABLE,
            )
        manifest = self._manifest
        if compatibility.codex_version != manifest.header.codex_version:
            try:
                older = parse_agent_release_version(compatibility.codex_version) < self._release_version
            except ValueError:
                older = False
            if older:
                return CodexCompatibilityResult(
                    decision=CodexCompatibilityDecision.UPGRADE_REQUIRED,
                    reason=CodexCompatibilityReason.VERSION_BELOW_MINIMUM,
                )
            return CodexCompatibilityResult(
                decision=CodexCompatibilityDecision.READ_ONLY,
                reason=CodexCompatibilityReason.UNKNOWN_VERSION_READ_ONLY,
            )
        if manifest.header.review_status != AppServerSchemaReviewStatus.APPROVED:
            return CodexCompatibilityResult(
                decision=CodexCompatibilityDecision.BLOCKED,
                reason=CodexCompatibilityReason.MANIFEST_NOT_APPROVED,
            )
        if (
            compatibility.agent_protocol_version
            not in manifest.detail.supported_agent_protocol_versions
        ):
            return CodexCompatibilityResult(
                decision=CodexCompatibilityDecision.UPGRADE_REQUIRED,
                reason=CodexCompatibilityReason.AGENT_PROTOCOL_NOT_SUPPORTED,
            )
        if compatibility.app_server_schema_digest != manifest.detail.json_schema_bundle_sha256:
            return CodexCompatibilityResult(
                decision=CodexCompatibilityDecision.READ_ONLY,
                reason=CodexCompatibilityReason.UNKNOWN_SCHEMA_READ_ONLY,
            )
        supported_capabilities = {capability.code for capability in manifest.detail.capabilities}
        if not compatibility.capabilities.issubset(supported_capabilities):
            return CodexCompatibilityResult(
                decision=CodexCompatibilityDecision.BLOCKED,
                reason=CodexCompatibilityReason.CAPABILITY_MISSING,
            )
        return CodexCompatibilityResult(
            decision=CodexCompatibilityDecision.COMPATIBLE,
            reason=CodexCompatibilityReason.SUPPORTED,
        )
