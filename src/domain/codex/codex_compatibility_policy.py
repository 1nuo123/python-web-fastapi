"""实际调用契约授权与旧版 Agent 精确档案兼容决策。"""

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
from src.core.codex_contract.app_server_used_contract import (
    AppServerContractEvaluation,
    CodexCommandAuthorization,
    CodexCompatibilityState,
    UsedProtocolContract,
)
from src.core.codex_contract.app_server_used_contract import (
    UsedContractCapabilityGroup as Group,
)
from src.core.codex_contract.product_command_contract import (
    CodexProductCommandCatalog,
    CodexProductCommandCode,
)
from src.domain.auth.auth_scope_code import AuthScopeCode
from src.domain.codex.agent_command_policy import WRITE_COMMAND_TYPES
from src.domain.codex.codex_authorization_policy import (
    CODEX_TOOL_EXECUTION_AUTHORIZATION_REQUIREMENT,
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
    """结构证据是权限上限，服务端可以进一步收紧。"""

    @staticmethod
    def from_capabilities(
        contract: UsedProtocolContract,
        verified: frozenset[str],
        observed_version: str | None,
        reasons: tuple[str, ...],
    ) -> AppServerContractEvaluation:
        optional = {
            m.capability_id for m in contract.methods if m.capability_group == Group.OPTIONAL
        }
        required = {
            Group.WRITE_CORE,
            Group.EXECUTION_SETTINGS,
            Group.APPROVALS,
            Group.NOTIFICATIONS,
        }
        bounded = Group.BOUNDED_CONTENT in verified and Group.CORE_READ in verified
        if Group.CORE_READ not in verified:
            state = CodexCompatibilityState.SAVED_DATA_ONLY
        elif not required.issubset(verified):
            state = CodexCompatibilityState.ONLINE_READ_VERIFIED
        elif not optional.issubset(verified) or not bounded:
            state = CodexCompatibilityState.CAPABILITY_DEGRADED
        else:
            state = CodexCompatibilityState.COMPATIBLE
        commands = frozenset(
            p.command.value
            for p in CodexProductCommandCatalog().build()
            if state != CodexCompatibilityState.SAVED_DATA_ONLY
            and (not p.mutation or state != CodexCompatibilityState.ONLINE_READ_VERIFIED)
            and (p.command.value not in optional or p.command.value in verified)
        )
        if bounded:
            commands |= {"content.read"}
        return AppServerContractEvaluation(
            state,
            observed_version,
            contract.contract_digest,
            contract.evaluator_version,
            verified,
            commands,
            bounded,
            reasons,
        )

    @staticmethod
    def resolve_allowed_commands(
        evaluation: AppServerContractEvaluation,
        *,
        accepted_digests: frozenset[str],
        minimum_codex_version: str,
        blocked_codex_versions: frozenset[str],
        user_scopes: frozenset[str],
        execution_lease_active: bool,
    ) -> CodexCommandAuthorization:
        reasons = evaluation.degradation_reasons
        state = evaluation.state
        version = evaluation.observed_codex_version
        reason: str | None = None
        if evaluation.used_contract_digest not in accepted_digests:
            reason = "contract.digest_untrusted"
        elif version is None:
            reason = None if reasons else "cli.missing"
            state = CodexCompatibilityState.SAVED_DATA_ONLY
        elif version in blocked_codex_versions:
            reason = "version.blocked"
        else:
            try:
                if parse_agent_release_version(version) < parse_agent_release_version(
                    minimum_codex_version
                ):
                    reason = "version.below_minimum"
            except ValueError:
                reason = "version.invalid"
        if reason or state == CodexCompatibilityState.SAVED_DATA_ONLY:
            return CodexCommandAuthorization(
                CodexCompatibilityState.SAVED_DATA_ONLY,
                frozenset(),
                tuple(dict.fromkeys((reason, *reasons))) if reason else reasons,
            )
        allowed: set[str] = set()
        if execution_lease_active:
            for policy in CodexProductCommandCatalog().build():
                if not policy.mutation:
                    scope = AuthScopeCode.CODEX_READ
                elif state == CodexCompatibilityState.ONLINE_READ_VERIFIED:
                    continue
                elif policy.command == CodexProductCommandCode.APPROVAL_DECISION:
                    scope = AuthScopeCode.CODEX_APPROVE
                else:
                    scope = AuthScopeCode.CODEX_OPERATE
                    if policy.command.value in WRITE_COMMAND_TYPES and not user_scopes.issuperset(
                        CODEX_TOOL_EXECUTION_AUTHORIZATION_REQUIREMENT.required_scopes
                    ):
                        continue
                if scope.value in user_scopes:
                    allowed.add(policy.command.value)
            if evaluation.bounded_content_enabled and "thread.read" in allowed:
                allowed.add("content.read")
        return CodexCommandAuthorization(
            state, evaluation.allowed_commands.intersection(allowed), reasons
        )

    def __init__(
        self,
        manifest: AppServerSchemaManifestEnvelope,
        contract: UsedProtocolContract | None = None,
    ) -> None:
        self.contract = contract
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
                older = (
                    parse_agent_release_version(compatibility.codex_version) < self._release_version
                )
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
