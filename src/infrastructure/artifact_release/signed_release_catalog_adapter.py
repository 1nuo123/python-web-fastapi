"""将一次已验证的目录快照绑定到同版 EXE 与分离回执。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

from src.core.artifact_release_contract.artifact_contract import (
    ArtifactIdentity,
    ArtifactReleaseEnvelope,
)
from src.core.artifact_release_contract.runtime_contract import ArtifactReleaseRuntimeSettings
from src.core.codex_contract.agent_release_manifest_contract import (
    AGENT_EXECUTABLE_FILE_NAME,
    CATALOG_LIMIT,
    RECEIPT_LIMIT,
    AgentReleaseCatalogPayload,
    SignedAgentReleaseCatalog,
)
from src.infrastructure.artifact_release.release_catalog_store import ReleaseCatalogStore
from src.infrastructure.artifact_release.safe_downloader import SafeDownloader


class SignedReleaseCatalogAdapter:
    def __init__(
        self, settings: ArtifactReleaseRuntimeSettings, downloader: SafeDownloader
    ) -> None:
        self.settings = settings
        self._downloader = downloader
        self.store = ReleaseCatalogStore(Path(settings.staging_root), settings.channel)
        self._payload: AgentReleaseCatalogPayload | None = None

    async def read(self) -> AgentReleaseCatalogPayload:
        self._payload = None
        raw = await self._downloader.read(self.settings.catalog_url, CATALOG_LIMIT)
        signed = SignedAgentReleaseCatalog.model_validate_json(raw)
        self._payload = await asyncio.to_thread(
            self.store.accept, signed, self.settings.trusted_release_public_keys
        )
        return self._payload

    async def resolve(self, identity: ArtifactIdentity) -> ArtifactReleaseEnvelope:
        item = self._payload
        if (
            item is None
            or not item.available
            or identity.version != item.version
            or identity.artifact_name != AGENT_EXECUTABLE_FILE_NAME
            or identity.digest_sha256 != item.runtime_exe.sha256
        ):
            raise ValueError("release.unexpected_artifact")
        url = str(item.runtime_exe.url)
        parsed = urlsplit(url)
        receipt_url = parsed._replace(path=parsed.path + ".sig.json").geturl()
        receipt = await self._downloader.read(receipt_url, RECEIPT_LIMIT)
        return ArtifactReleaseEnvelope(
            identity=identity,
            url=url,
            size_bytes=item.runtime_exe.size_bytes,
            receipt=receipt,
            source_revision=item.source_revision,
        )
