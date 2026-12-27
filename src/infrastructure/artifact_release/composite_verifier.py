"""摘要、签名回执与可选的 Windows 证书校验。"""

from __future__ import annotations

from src.application.ports.artifact_release_port import ArtifactVerifierPort
from src.core.artifact_release_contract.artifact_contract import (
    ArtifactReleaseEnvelope,
    ArtifactVerificationResult,
)
from src.core.artifact_release_contract.runtime_contract import ArtifactReleaseRuntimeSettings
from src.core.codex_contract.agent_release_manifest_contract import AgentExecutableReceipt
from src.infrastructure.artifact_release.ed25519_release_verifier import Ed25519ReleaseVerifier


class CompositeArtifactVerifier(ArtifactVerifierPort):
    def __init__(
        self,
        digest_verifier: ArtifactVerifierPort,
        settings: ArtifactReleaseRuntimeSettings,
        platform_verifier: ArtifactVerifierPort | None = None,
    ) -> None:
        self._digest_verifier = digest_verifier
        self._settings = settings
        self._platform_verifier = platform_verifier

    async def verify(
        self, envelope: ArtifactReleaseEnvelope, content: bytes
    ) -> ArtifactVerificationResult:
        result = await self._digest_verifier.verify(envelope, content)
        receipt = Ed25519ReleaseVerifier.verify_receipt(
            AgentExecutableReceipt.model_validate_json(envelope.receipt),
            self._settings.trusted_release_public_keys,
        )
        if (
            receipt.channel != self._settings.channel
            or receipt.version != envelope.identity.version
            or receipt.sha256 != envelope.identity.digest_sha256
            or receipt.file_name != envelope.identity.artifact_name
            or receipt.size_bytes != len(content)
            or receipt.size_bytes != envelope.size_bytes
            or receipt.source_revision != envelope.source_revision
        ):
            raise ValueError("release.receipt_mismatch")
        if self._platform_verifier is not None:
            return await self._platform_verifier.verify(envelope, content)
        return result.model_copy(update={"signature_verified": True})
