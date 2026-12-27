"""签名发布目录、下载边界与双槽更新配置。"""

from __future__ import annotations

import re
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from src.core.codex_contract.agent_release_manifest_contract import (
    AgentReleaseChannel,
    ReleasePublicKeys,
    ReleaseVersion,
    Sha256,
    validate_release_url,
)

DEFAULT_DOWNLOAD_HOSTS = (
    "github.com",
    "objects.githubusercontent.com",
)


class AgentReleaseBootstrapSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = False
    channel: AgentReleaseChannel
    catalog_url: Annotated[str, AfterValidator(validate_release_url)]
    trusted_release_public_keys: ReleasePublicKeys
    allowed_download_hosts: tuple[str, ...] = Field(default=DEFAULT_DOWNLOAD_HOSTS, min_length=1)
    authenticode_signer_sha256_allowlist: tuple[Sha256, ...] = ()
    max_download_bytes: int = Field(default=536870912, gt=0)
    request_timeout_seconds: int = Field(default=60, gt=0, le=600)
    health_timeout_seconds: int = Field(default=60, gt=0, le=600)
    minimum_security_version: ReleaseVersion = "0.0.0"

    @field_validator("allowed_download_hosts")
    @classmethod
    def validate_hosts(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        hosts = tuple(value.lower().rstrip(".") for value in values)
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", host) for host in hosts):
            raise ValueError("下载白名单只允许规范化主机名。")
        return hosts

    @model_validator(mode="after")
    def validate_source(self) -> AgentReleaseBootstrapSettings:
        if self.enabled and not self.trusted_release_public_keys:
            raise ValueError("启用更新前必须配置 Ed25519 公钥。")
        if urlsplit(self.catalog_url).hostname not in self.allowed_download_hosts:
            raise ValueError("发布目录必须位于允许的下载主机。")
        return self


class ArtifactReleaseRuntimeSettings(AgentReleaseBootstrapSettings):
    staging_root: str = Field(min_length=1)
    launcher_version: ReleaseVersion
