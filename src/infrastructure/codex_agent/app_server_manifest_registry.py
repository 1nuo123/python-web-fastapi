"""已审核 App Server schema manifest 目录加载器。"""

from __future__ import annotations

import hashlib
import sys
from functools import cached_property
from pathlib import Path

from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerSchemaManifestEnvelope,
    AppServerSchemaReviewStatus,
)
from src.core.codex_contract.app_server_used_contract import EVALUATOR_VERSION, UsedProtocolContract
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
    def used_contract(self) -> UsedProtocolContract:
        contract = UsedProtocolContract.model_validate_json(
            (self._protocol_root / "used_protocol_contract.json").read_bytes()
        )
        if (
            contract.digest() != contract.contract_digest
            or contract.evaluator_version != EVALUATOR_VERSION
        ):
            raise AppServerManifestValidationError("产品调用契约摘要或版本不一致。")
        return contract

    @property
    def release_version(self) -> str:
        return self.used_contract.baseline_codex_version

    @cached_property
    def _manifest(self) -> AppServerSchemaManifestEnvelope:
        manifest = AppServerSchemaManifestEnvelope.model_validate_json(
            (self._protocol_root / self.release_version / "manifest.json").read_bytes()
        )
        if manifest.header.codex_version != self.release_version:
            raise AppServerManifestValidationError("App Server manifest 与基线不一致。")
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

    def evaluate_runtime(
        self, compatibility: CodexConnectionCompatibilityTuple
    ) -> CodexCompatibilityResult:
        """诊断、连接握手和控制面使用同一版本规则。"""
        return self.build_policy().evaluate_connection(compatibility)

    def build_policy(self) -> CodexCompatibilityPolicy:
        return CodexCompatibilityPolicy(self._manifest, self.used_contract)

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
