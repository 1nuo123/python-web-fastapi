"""生成 Windows Agent 安装包公开 bootstrap TOML。"""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, TypedDict

import rtoml
from pydantic import BaseModel, ConfigDict, model_validator

from src.cli.cli_logging import configure_cli_stderr_logging
from src.core.artifact_release_contract.runtime_contract import (
    DEFAULT_DOWNLOAD_HOSTS,
    AgentReleaseBootstrapSettings,
)
from src.core.codex_contract.agent_release_manifest_contract import AgentReleaseChannel
from src.infrastructure.codex_agent.agent_configuration import (
    AgentBootstrapConnectionSettings,
    AgentBootstrapSettings,
    AgentDevelopmentBootstrapConnectionSettings,
    AgentLocalBootstrapConnectionSettings,
)

logger = logging.getLogger(__name__)


class AgentBootstrapBuildCommand(BaseModel):
    """bootstrap 生成命令。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    output: Path
    deployment_state: Literal["configured", "development", "local", "unconfigured"] = "configured"
    public_origin: str | None = None
    development_origin: str | None = None
    local_origin: str | None = None
    agent_version: str
    minimum_codex_version: str = "0.177.3"
    blocked_codex_versions: tuple[str, ...] = ()
    release: AgentReleaseBootstrapSettings | None = None

    def build_connection_settings(
        self,
    ) -> (
        AgentBootstrapConnectionSettings
        | AgentDevelopmentBootstrapConnectionSettings
        | AgentLocalBootstrapConnectionSettings
    ):
        """构造与部署类型匹配并经过边界校验的控制面入口。"""

        if self.deployment_state == "local":
            if self.local_origin is None:
                raise ValueError("本地验收安装包必须提供回环origin。")
            return AgentLocalBootstrapConnectionSettings.from_local_origin(self.local_origin)
        if self.deployment_state == "development":
            if self.development_origin is None:
                raise ValueError("开发安装包必须提供开发TLS origin。")
            return AgentDevelopmentBootstrapConnectionSettings.from_development_origin(
                self.development_origin
            )
        if self.public_origin is None:
            raise ValueError("正式安装包必须提供公网origin。")
        return AgentBootstrapConnectionSettings.from_public_origin(self.public_origin)

    @model_validator(mode="after")
    def validate_public_release_inputs(self) -> AgentBootstrapBuildCommand:
        if self.deployment_state == "unconfigured":
            if (
                self.public_origin is not None
                or self.development_origin is not None
                or self.local_origin is not None
            ):
                raise ValueError("未配置安装包不得包含服务器地址。")
            if self.release is not None and self.release.enabled:
                raise ValueError("未配置安装包不得启用自动更新。")
            return self
        if self.deployment_state == "local":
            if self.public_origin is not None or self.development_origin is not None:
                raise ValueError("本地验收安装包不得包含公网origin。")
            if self.release is not None and self.release.enabled:
                raise ValueError("本地验收安装包不得启用自动更新。")
            self.build_connection_settings()
            return self
        if self.deployment_state == "development":
            if self.public_origin is not None or self.local_origin is not None:
                raise ValueError("开发安装包不得包含公网或回环origin。")
            if self.release is not None and self.release.enabled:
                raise ValueError("开发安装包不得启用自动更新。")
            self.build_connection_settings()
            return self
        if self.local_origin is not None:
            raise ValueError("正式安装包不得包含本地origin。")
        if self.development_origin is not None:
            raise ValueError("正式安装包不得包含开发origin。")
        self.build_connection_settings()
        return self


class AgentBootstrapPayload(TypedDict, total=False):
    """bootstrap TOML 的强类型序列化结构。"""

    deployment_state: Literal["configured", "development", "local", "unconfigured"]
    connection: dict[str, str]
    agent_version: str
    minimum_codex_version: str
    blocked_codex_versions: tuple[str, ...]
    default_workspace_key: str
    default_workspace_name: str
    release: dict[str, object]


class CodexAgentBootstrapBuilder:
    """把发布输入收敛为 AgentBootstrapSettings 可直接加载的 TOML。"""

    def build(self, command: AgentBootstrapBuildCommand) -> None:
        """原子写入不含敏感信息的 bootstrap 文件。"""

        payload: AgentBootstrapPayload = {
            "deployment_state": command.deployment_state,
            "agent_version": command.agent_version,
            "minimum_codex_version": command.minimum_codex_version,
            "blocked_codex_versions": command.blocked_codex_versions,
            "default_workspace_key": "default",
            "default_workspace_name": "默认工作区",
        }
        if command.deployment_state != "unconfigured":
            connection = command.build_connection_settings()
            payload["connection"] = connection.model_dump(mode="json")
        if command.release is not None:
            payload["release"] = command.release.model_dump(mode="json")
        AgentBootstrapSettings.model_validate(payload)
        command.output.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = command.output.with_suffix(f"{command.output.suffix}.tmp")
        rtoml.dump(payload, temporary_path)
        temporary_path.replace(command.output)


class CodexAgentBootstrapCli:
    """bootstrap 生成命令行入口。"""

    def execute(self, argv: Sequence[str] | None = None) -> int:
        """解析发布参数并生成 bootstrap。"""

        configure_cli_stderr_logging()
        parser = argparse.ArgumentParser(description="生成 Codex Remote Agent bootstrap")
        parser.add_argument("--output", required=True, type=Path)
        parser.add_argument("--unconfigured", action="store_true")
        parser.add_argument("--public-origin")
        parser.add_argument("--development-origin")
        parser.add_argument("--local-origin")
        parser.add_argument("--agent-version", required=True)
        parser.add_argument("--minimum-codex-version", default="0.177.3")
        parser.add_argument("--blocked-codex-version", action="append", default=[])
        parser.add_argument("--enable-release", action="store_true")
        parser.add_argument("--channel", choices=[item.value for item in AgentReleaseChannel])
        parser.add_argument("--catalog-url")
        parser.add_argument(
            "--trusted-release-public-keys",
            type=Path,
            help="JSON mapping of key IDs to raw Ed25519 public keys (base64)",
        )
        parser.add_argument("--allowed-download-host", action="append", default=[])
        parser.add_argument("--authenticode-signer-sha256", action="append", default=[])
        parser.add_argument("--minimum-security-version", default="0.0.0")
        arguments = parser.parse_args(argv)
        deployment_state: Literal["configured", "development", "local", "unconfigured"] = (
            "configured"
        )
        if arguments.unconfigured:
            deployment_state = "unconfigured"
        elif arguments.local_origin is not None:
            deployment_state = "local"
        elif arguments.development_origin is not None:
            deployment_state = "development"
        release = None
        if (
            arguments.enable_release
            or arguments.channel
            or arguments.catalog_url
            or arguments.trusted_release_public_keys
        ):
            if not (
                arguments.channel
                and arguments.catalog_url
                and arguments.trusted_release_public_keys
            ):
                parser.error("请同时提供发布渠道、签名目录地址和公钥集。")
            keys = json.loads(arguments.trusted_release_public_keys.read_text("utf-8-sig"))
            if not keys:
                parser.error("发布公钥集不能为空。")
            release = AgentReleaseBootstrapSettings(
                enabled=arguments.enable_release,
                channel=AgentReleaseChannel(arguments.channel),
                catalog_url=arguments.catalog_url,
                trusted_release_public_keys=keys,
                allowed_download_hosts=tuple(
                    arguments.allowed_download_host or DEFAULT_DOWNLOAD_HOSTS
                ),
                authenticode_signer_sha256_allowlist=tuple(
                    item.lower() for item in arguments.authenticode_signer_sha256
                ),
                minimum_security_version=arguments.minimum_security_version,
            )
        command = AgentBootstrapBuildCommand(
            output=arguments.output,
            deployment_state=deployment_state,
            public_origin=arguments.public_origin,
            development_origin=arguments.development_origin,
            local_origin=arguments.local_origin,
            agent_version=arguments.agent_version,
            minimum_codex_version=arguments.minimum_codex_version,
            blocked_codex_versions=tuple(arguments.blocked_codex_version),
            release=release,
        )
        CodexAgentBootstrapBuilder().build(command)
        logger.info("Agent bootstrap 已生成：%s", command.output)
        return 0


if __name__ == "__main__":
    raise SystemExit(CodexAgentBootstrapCli().execute())
