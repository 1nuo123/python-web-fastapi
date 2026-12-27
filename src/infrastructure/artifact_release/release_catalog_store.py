"""按渠道串行提交已验证目录及不可回退的安全下限。"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import portalocker
from pydantic import BaseModel, ConfigDict, Field

from src.core.codex_contract.agent_release_manifest_contract import (
    AgentReleaseCatalogPayload,
    AgentReleaseChannel,
    ReleaseVersion,
    SignedAgentReleaseCatalog,
    parse_agent_release_version,
)
from src.infrastructure.artifact_release.ed25519_release_verifier import (
    Ed25519ReleaseVerifier,
    ReleaseVerificationError,
)


def atomic_write_json(path: Path, value: BaseModel) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(value.model_dump_json().encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class _CatalogState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    floor: ReleaseVersion
    digests: dict[str, tuple[str, str]] = Field(default_factory=dict)
    latest: SignedAgentReleaseCatalog | None = None
    failed_boot_sha256: str | None = None
    published_at: datetime | None = None


class ReleaseCatalogStore:
    def __init__(self, root: Path, channel: AgentReleaseChannel) -> None:
        self._channel = channel
        self._path = root / f"catalog-{channel.value}.json"

    def _read(self) -> _CatalogState:
        try:
            return _CatalogState.model_validate_json(self._path.read_bytes())
        except FileNotFoundError:
            return _CatalogState(floor="0.0.0")

    def minimum(self, configured: str) -> str:
        return max(configured, self._read().floor, key=parse_agent_release_version)

    def remember_boot_failure(self, digest: str) -> None:
        """Do not repeatedly install the same bytes after exhausting the restart budget."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(self._path.with_suffix(".lock"), timeout=5):
            state = self._read()
            state.failed_boot_sha256 = digest
            atomic_write_json(self._path, state)

    def failed_first_boot(self, digest: str) -> bool:
        return self._read().failed_boot_sha256 == digest

    def _validate(
        self, signed: SignedAgentReleaseCatalog, keys: Mapping[str, str], state: _CatalogState
    ) -> AgentReleaseCatalogPayload:
        payload = Ed25519ReleaseVerifier.verify_catalog(signed, keys)
        if payload.channel != self._channel:
            raise ReleaseVerificationError("release.channel_mismatch")
        if parse_agent_release_version(
            payload.minimum_security_version
        ) < parse_agent_release_version(state.floor):
            raise ReleaseVerificationError("release.security_regression")
        if state.published_at and payload.published_at < state.published_at:
            raise ReleaseVerificationError("release.stale_catalog")
        if payload.published_at > datetime.now(UTC):
            raise ReleaseVerificationError("release.not_yet_published")
        known = state.digests.get(payload.version)
        if known and known != (payload.installer_msi.sha256, payload.runtime_exe.sha256):
            raise ReleaseVerificationError("release.version_conflict")
        return payload

    def accept(
        self, signed: SignedAgentReleaseCatalog, keys: Mapping[str, str]
    ) -> AgentReleaseCatalogPayload:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with portalocker.Lock(self._path.with_suffix(".lock"), timeout=5):
            state = self._read()
            payload = self._validate(signed, keys, state)
            if state.latest != signed:
                state.latest = signed
                state.published_at = payload.published_at
                state.floor = payload.minimum_security_version
                state.digests[payload.version] = (
                    payload.installer_msi.sha256,
                    payload.runtime_exe.sha256,
                )
                atomic_write_json(self._path, state)
            return payload

    def last_verified(self, keys: Mapping[str, str]) -> AgentReleaseCatalogPayload | None:
        state = self._read()
        if state.latest is None:
            return None
        return self._validate(state.latest, keys, state)
