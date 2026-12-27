"""按渠道单飞读取经过签名和安全下限校验的 Agent 发布目录。"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from src.core.codex_contract.agent_release_manifest_contract import (
    CATALOG_LIMIT,
    AgentReleaseCatalogPayload,
    AgentReleaseChannel,
    SignedAgentReleaseCatalog,
)
from src.core.codex_contract.codex_runtime_contract import CodexRuntimeSettings
from src.infrastructure.artifact_release.release_catalog_store import ReleaseCatalogStore
from src.infrastructure.artifact_release.safe_downloader import check_release_url

logger = logging.getLogger(__name__)


class CodexAgentReleaseCatalogService:
    def __init__(
        self,
        settings: CodexRuntimeSettings,
        *,
        client_provider: Callable[[], httpx.Client],
        state_root: Path | None = None,
    ) -> None:
        self._client = client_provider
        self._root = (
            state_root
            or Path(
                os.getenv("LOCALAPPDATA")
                or os.getenv("XDG_DATA_HOME")
                or Path.home() / ".local" / "share"
            )
            / "python-web-fastapi"
            / "agent-releases"
        )
        self._locks = {channel: asyncio.Lock() for channel in AgentReleaseChannel}
        self._deadline: dict[AgentReleaseChannel, float] = {}
        self._invalid: set[AgentReleaseChannel] = set()
        self.reload(settings)

    def reload(self, settings: CodexRuntimeSettings) -> None:
        self.channel = settings.agent_release_channel
        self._catalogs = settings.agent_release_catalogs
        self._deadline.clear()
        self._invalid.clear()

    async def get_current(self, channel: AgentReleaseChannel) -> AgentReleaseCatalogPayload | None:
        async with self._locks[channel]:
            catalogs = self._catalogs
            config = catalogs.get(channel)
            if not config or not config.trusted_release_public_keys:
                return None
            store = ReleaseCatalogStore(self._root, channel)
            keys = config.trusted_release_public_keys
            try:
                if time.monotonic() >= self._deadline.get(channel, 0):
                    try:
                        signed = await asyncio.to_thread(self._read, config.catalog_url)
                        if catalogs is not self._catalogs:
                            return None
                        await asyncio.to_thread(store.accept, signed, keys)
                        self._invalid.discard(channel)
                    except httpx.HTTPStatusError as exc:
                        if (
                            exc.response.status_code not in (408, 429)
                            and exc.response.status_code < 500
                        ):
                            raise
                    except (httpx.TransportError, TimeoutError):
                        pass
                    finally:
                        if catalogs is self._catalogs:
                            self._deadline[channel] = (
                                time.monotonic() + config.refresh_interval_seconds
                            )
                if channel in self._invalid:
                    return None
                current = await asyncio.to_thread(store.last_verified, keys)
                return current if catalogs is self._catalogs else None
            except Exception as exc:
                if catalogs is self._catalogs:
                    self._invalid.add(channel)
                logger.warning(
                    "Agent 发布目录不可用 %s %s",
                    channel,
                    getattr(exc, "reason_code", type(exc).__name__),
                )
                return None

    def _read(self, url: str) -> SignedAgentReleaseCatalog:
        client = self._client()
        hosts = {
            urlsplit(url).hostname or "",
            "github.com",
            "objects.githubusercontent.com",
            "release-assets.githubusercontent.com",
        }
        for _ in range(6):
            check_release_url(url, hosts)
            with client.stream(
                "GET", url, follow_redirects=False, headers={"Accept-Encoding": "identity"}
            ) as response:
                if response.has_redirect_location:
                    url = str(response.url.join(response.headers["location"]))
                    continue
                response.raise_for_status()
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=8192):
                    if len(raw) + len(chunk) > CATALOG_LIMIT:
                        raise ValueError("release.catalog_size")
                    raw.extend(chunk)
                return SignedAgentReleaseCatalog.model_validate_json(raw)
        raise ValueError("release.redirect_limit")
