"""离线发布方、控制面和 Windows Agent 共用的签名目录与回执。"""

from __future__ import annotations

import base64
import json
import re
from enum import StrEnum
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    PositiveInt,
    field_validator,
    model_validator,
)

AGENT_RELEASE_MANIFEST_TARGET_PATH = "release-catalog.json"
AGENT_EXECUTABLE_FILE_NAME = "codex-remote-agent.exe"
AGENT_INSTALLER_FILE_NAME = "CodexRemoteAgent.msi"
CATALOG_LIMIT = 128 * 1024
RECEIPT_LIMIT = 16 * 1024


def parse_agent_release_version(value: str) -> tuple[int, int, int]:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("Agent 版本必须使用 major.minor.patch 格式。")
    major, minor, patch = value.split(".")
    return int(major), int(minor), int(patch)


def _version(value: str) -> str:
    if ".".join(map(str, parse_agent_release_version(value))) != value:
        raise ValueError("版本号不得包含前导零。")
    return value


def validate_release_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.fragment
        or "\\" in value
        or parsed.port not in (None, 443)
    ):
        raise ValueError("发布地址必须使用不含凭据的 HTTPS URL。")
    return value


def decode_public_key(value: str) -> bytes:
    raw = base64.b64decode(value, validate=True)
    if len(raw) != 32:
        raise ValueError("Ed25519 公钥必须是 32 字节的原始公钥。")
    return raw


def _validate_key(value: str) -> str:
    decode_public_key(value)
    return value


ReleaseVersion = Annotated[str, Field(max_length=64), AfterValidator(_version)]
ReleaseKeyId = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")]
ReleasePublicKeys = dict[ReleaseKeyId, Annotated[str, AfterValidator(_validate_key)]]
Sha256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Revision = Annotated[str, Field(min_length=1, max_length=128)]


class AgentReleaseChannel(StrEnum):
    INTERNAL = "internal"
    PRODUCTION = "production"
    DEVELOPMENT = "development"


class _ReleaseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentReleaseArtifact(_ReleaseModel):
    url: HttpUrl
    size_bytes: PositiveInt
    sha256: Sha256

    @field_validator("url")
    @classmethod
    def require_https(cls, value: HttpUrl) -> HttpUrl:
        validate_release_url(str(value))
        return value


class AgentReleaseInstallerArtifact(AgentReleaseArtifact):
    automatic_updates_enabled: bool


class AgentReleaseCatalogPayload(_ReleaseModel):
    product: Literal["codex-remote-agent"]
    channel: AgentReleaseChannel
    platform: Literal["windows"]
    architecture: Literal["x86_64"]
    version: ReleaseVersion
    minimum_launcher_version: ReleaseVersion
    minimum_security_version: ReleaseVersion
    published_at: AwareDatetime
    expires_at: AwareDatetime
    available: bool
    rollout_percent: int = Field(ge=0, le=100)
    forced: bool
    source_repository: str = Field(min_length=1, max_length=256)
    source_revision: Revision
    source_dirty: bool
    installer_msi: AgentReleaseInstallerArtifact
    runtime_exe: AgentReleaseArtifact

    @model_validator(mode="after")
    def validate_bounds(self) -> AgentReleaseCatalogPayload:
        if self.expires_at <= self.published_at:
            raise ValueError("发布有效期无效。")
        if any(
            parse_agent_release_version(v) > parse_agent_release_version(self.version)
            for v in (self.minimum_security_version, self.minimum_launcher_version)
        ):
            raise ValueError("最低版本超出发布版本。")
        return self


class _SignedEnvelope(_ReleaseModel):
    key_id: ReleaseKeyId
    canonical_payload_json: str = Field(min_length=1, max_length=CATALOG_LIMIT)
    signature_ed25519_base64: str = Field(min_length=1, max_length=128)


class SignedAgentReleaseCatalog(_SignedEnvelope):
    """已签名的发布目录。"""


class AgentExecutableReceipt(_SignedEnvelope):
    """EXE 旁的分离回执。"""


class AgentExecutableReceiptPayload(_ReleaseModel):
    product: Literal["codex-remote-agent"]
    file_name: Literal["codex-remote-agent.exe"]
    version: ReleaseVersion
    size_bytes: PositiveInt
    sha256: Sha256
    channel: AgentReleaseChannel
    source_revision: Revision


def canonical_payload_json(
    payload: AgentReleaseCatalogPayload | AgentExecutableReceiptPayload,
) -> str:
    return json.dumps(
        payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


class CodexAgentReleaseDownloadEnvelope(_ReleaseModel):
    kind: Literal["codex_agent_release"] = "codex_agent_release"
    schema_version: Literal["2.0"] = "2.0"
    detail: AgentReleaseCatalogPayload | None
