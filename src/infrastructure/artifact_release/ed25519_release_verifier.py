"""验证签名后解析，并校验规范化字节完全一致。"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TypeVar

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import ValidationError

from src.core.codex_contract.agent_release_manifest_contract import (
    AgentExecutableReceipt,
    AgentExecutableReceiptPayload,
    AgentReleaseCatalogPayload,
    AgentReleaseChannel,
    SignedAgentReleaseCatalog,
    canonical_payload_json,
    decode_public_key,
)

Payload = TypeVar("Payload", AgentReleaseCatalogPayload, AgentExecutableReceiptPayload)


class ReleaseVerificationError(ValueError):
    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class Ed25519ReleaseVerifier:
    @staticmethod
    def _verify(
        envelope: SignedAgentReleaseCatalog | AgentExecutableReceipt,
        trusted_keys: Mapping[str, str],
        model: type[Payload],
    ) -> Payload:
        key = trusted_keys.get(envelope.key_id)
        if key is None:
            raise ReleaseVerificationError("release.unknown_key")
        try:
            raw = envelope.canonical_payload_json.encode("utf-8")
            signature = base64.b64decode(envelope.signature_ed25519_base64, validate=True)
            Ed25519PublicKey.from_public_bytes(decode_public_key(key)).verify(signature, raw)
        except (ValueError, InvalidSignature) as exc:
            raise ReleaseVerificationError("release.invalid_signature") from exc
        try:
            payload = model.model_validate_json(raw)
        except ValidationError as exc:
            raise ReleaseVerificationError("release.invalid_payload") from exc
        if canonical_payload_json(payload).encode("utf-8") != raw:
            raise ReleaseVerificationError("release.noncanonical_payload")
        return payload

    @classmethod
    def verify_catalog(
        cls, envelope: SignedAgentReleaseCatalog, trusted_keys: Mapping[str, str]
    ) -> AgentReleaseCatalogPayload:
        catalog = cls._verify(envelope, trusted_keys, AgentReleaseCatalogPayload)
        if catalog.expires_at <= datetime.now(UTC):
            raise ReleaseVerificationError("release.expired")
        return catalog

    @classmethod
    def historical_security_floor(
        cls,
        envelope: SignedAgentReleaseCatalog,
        trusted_keys: Mapping[str, str],
        channel: AgentReleaseChannel,
    ) -> str:
        """Only the publisher may compare a signed predecessor's floor after expiry."""
        previous = cls._verify(envelope, trusted_keys, AgentReleaseCatalogPayload)
        if previous.channel != channel:
            raise ReleaseVerificationError("release.channel_mismatch")
        return previous.minimum_security_version

    @classmethod
    def verify_receipt(
        cls, receipt: AgentExecutableReceipt, trusted_keys: Mapping[str, str]
    ) -> AgentExecutableReceiptPayload:
        return cls._verify(receipt, trusted_keys, AgentExecutableReceiptPayload)
