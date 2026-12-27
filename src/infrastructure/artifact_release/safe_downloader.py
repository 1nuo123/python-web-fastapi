"""逐跳限制 HTTPS 主机和字节上限，拒绝隐式重定向。"""

from __future__ import annotations

import hashlib
from collections.abc import Collection
from urllib.parse import urlsplit

import httpx

from src.application.ports.artifact_release_port import ArtifactDownloaderPort
from src.core.artifact_release_contract.artifact_contract import ArtifactReleaseEnvelope
from src.core.artifact_release_contract.runtime_contract import ArtifactReleaseRuntimeSettings
from src.core.codex_contract.agent_release_manifest_contract import validate_release_url


def check_release_url(url: str, hosts: Collection[str]) -> None:
    validate_release_url(url)
    if urlsplit(url).hostname not in hosts or httpx.URL(url).host not in hosts:
        raise ValueError("release.host_denied")


class SafeDownloader(ArtifactDownloaderPort):
    def __init__(
        self, *, client: httpx.AsyncClient, settings: ArtifactReleaseRuntimeSettings
    ) -> None:
        self._client = client
        self._settings = settings

    async def read(self, url: str, limit: int) -> bytes:
        for _ in range(6):
            check_release_url(url, self._settings.allowed_download_hosts)
            async with self._client.stream(
                "GET", url, follow_redirects=False, headers={"Accept-Encoding": "identity"}
            ) as response:
                if response.has_redirect_location:
                    url = str(response.url.join(response.headers["location"]))
                    continue
                response.raise_for_status()
                if int(response.headers.get("content-length", "0")) > limit:
                    raise ValueError("release.size_exceeded")
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(data) + len(chunk) > limit:
                        raise ValueError("release.size_exceeded")
                    data.extend(chunk)
                return bytes(data)
        raise ValueError("release.redirect_limit")

    async def download(self, envelope: ArtifactReleaseEnvelope, target_url: str) -> bytes:
        if target_url != envelope.url or envelope.size_bytes > self._settings.max_download_bytes:
            raise ValueError("release.unexpected_artifact")
        content = await self.read(target_url, envelope.size_bytes)
        if (
            len(content) != envelope.size_bytes
            or hashlib.sha256(content).hexdigest() != envelope.identity.digest_sha256
        ):
            raise ValueError("release.artifact_mismatch")
        return content
