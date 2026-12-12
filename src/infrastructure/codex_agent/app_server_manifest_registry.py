"""已审核 App Server schema manifest 目录加载器。"""

from __future__ import annotations

import hashlib
import json
import sys
from functools import cached_property
from pathlib import Path

from src.core.codex_contract.agent_release_manifest_contract import parse_agent_release_version
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerSchemaManifestEnvelope,
    AppServerSchemaReviewStatus,
)
from src.domain.codex.codex_compatibility_policy import (
    CodexCompatibilityPolicy,
    CodexCompatibilityResult,
    CodexConnectionCompatibilityTuple,
)


class AppServerManifestValidationError(ValueError):
    """schema manifest 与目录中的官方生成物不一致。"""


class AppServerManifestRegistry:
    """每个运行实例仅校验一次发布档案。旧目录、手工版本参数不能扩展准入范围。"""

    def __init__(self, protocol_root: str | Path | None = None) -> None:
        bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))
        self._protocol_root = (
            Path(protocol_root) if protocol_root else bundle_root / "protocol/codex_app_server"
        )

    @cached_property
    def release_version(self) -> str:
        release = json.loads((self._protocol_root / "release.json").read_bytes())
        if not isinstance(release, dict) or set(release) != {"recommended_codex_version"}:
            raise AppServerManifestValidationError("App Server发行配置无效。")
        version = release["recommended_codex_version"]
        if not isinstance(version, str):
            raise AppServerManifestValidationError("App Server需要精确版本。")
        parse_agent_release_version(version)
        return version

    @cached_property
    def _manifest(self) -> AppServerSchemaManifestEnvelope:
        directory = self._protocol_root / self.release_version
        manifest = AppServerSchemaManifestEnvelope.model_validate_json(
            (directory / "manifest.json").read_bytes()
        )
        if manifest.header.codex_version != self.release_version:
            raise AppServerManifestValidationError("App Server manifest版本与发行配置不一致。")
        detail = manifest.detail
        for name, count, digest in (
            ("json-schema", detail.json_schema_file_count, detail.json_schema_bundle_sha256),
            ("typescript", detail.typescript_file_count, detail.typescript_bundle_sha256),
        ):
            if self._bundle(directory / name) != (count, digest):
                raise AppServerManifestValidationError(f"App Server {name}数量或摘要不匹配。")
        return manifest

    def select(self, codex_version: str) -> AppServerSchemaManifestEnvelope | None:
        if codex_version != self.release_version:
            return None
        if self._manifest.header.review_status != AppServerSchemaReviewStatus.APPROVED:
            return None
        return self._manifest

    def recommended_manifest(
        self, codex_version: str | None = None
    ) -> AppServerSchemaManifestEnvelope:
        """显式传入的版本仅用于断言，不能覆盖发行配置。"""
        manifest = self.select(self.release_version if codex_version is None else codex_version)
        if manifest is None:
            raise AppServerManifestValidationError(
                f"需要已审核的 Codex CLI {self.release_version}。"
            )
        return manifest

    def schema_string_enum(
        self, codex_version: str, schema_name: str, definition_name: str
    ) -> frozenset[str]:
        """从精确版本的冻结 schema 读取枚举，不另维护协议值集合。"""
        if self.select(codex_version) is None or Path(schema_name).name != schema_name:
            raise AppServerManifestValidationError("协议枚举必须来自已审核档案。")
        schema = json.loads(
            (self._protocol_root / codex_version / "json-schema" / "v2" / schema_name).read_bytes()
        )
        values = schema.get("definitions", {}).get(definition_name, {}).get("enum")
        if (
            not isinstance(values, list)
            or not values
            or any(not isinstance(value, str) for value in values)
        ):
            raise AppServerManifestValidationError("冻结 schema 缺少字符串枚举。")
        return frozenset(values)

    def evaluate_runtime(
        self, compatibility: CodexConnectionCompatibilityTuple
    ) -> CodexCompatibilityResult:
        """诊断、连接握手和控制面使用同一版本规则。"""
        return self.build_policy().evaluate_connection(compatibility)

    def matches_runtime_schema(self, codex_version: str, directory: Path) -> bool:
        """原始摘要仍校验发布物完整性；运行生成器的 JSON 键顺序不改变协议。"""
        frozen = self._protocol_root / codex_version / "json-schema"

        def documents(root: Path) -> dict[str, object]:
            return {
                path.relative_to(root).as_posix(): json.loads(path.read_bytes())
                for path in root.rglob("*.json")
            }

        return documents(frozen) == documents(directory)

    def build_policy(self) -> CodexCompatibilityPolicy:
        return CodexCompatibilityPolicy(self._manifest)

    def calculate_directory_digest(self, directory: str | Path) -> str:
        """按相对 POSIX 路径和原始字节计算稳定 SHA-256。"""

        return self._bundle(Path(directory))[1]

    @staticmethod
    def _bundle(root: Path) -> tuple[int, str]:
        if not root.is_dir():
            raise AppServerManifestValidationError("App Server schema目录不存在。")
        files = sorted(
            (path for path in root.rglob("*") if path.is_file()),
            key=lambda path: path.relative_to(root).as_posix(),
        )
        if not files:
            raise AppServerManifestValidationError("App Server schema目录为空。")
        digest = hashlib.sha256()
        for path in files:
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        return len(files), digest.hexdigest()
