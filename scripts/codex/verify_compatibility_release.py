"""发布门：档案完整性与逐版本真实 CLI 验收必须共同通过。"""

from __future__ import annotations
import argparse
import json
import hashlib
from pathlib import Path
from src.infrastructure.codex_agent.app_server_manifest_registry import AppServerManifestRegistry
from src.core.codex_contract.app_server_schema_manifest_contract import AppServerSchemaReviewStatus


def implementation_digest() -> str:
    """Bind evidence to the actual runtime/adapter implementation, not just a version label."""
    root = Path(__file__).resolve().parents[2]
    paths = set((root / "src/infrastructure/codex_agent").glob("*.py"))
    for folder in (
        "src/core/codex_contract",
        "src/domain/codex",
        "src/infrastructure/codex",
        "src/application/codex",
        "scripts/codex/acceptance",
    ):
        paths.update((root / folder).rglob("*.py"))
    paths.add(Path(__file__).resolve())
    paths.add(root / "src/api/endpoint_codex_agent/route_codex_agent_connect.py")
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_text(encoding="utf-8").replace("\r\n", "\n").encode())
        digest.update(b"\0")
    return digest.hexdigest()


def binary_evidence(binary: str) -> dict:
    """Record the resolved launcher and native artifact, without reading host credentials."""
    from src.infrastructure.codex_agent.app_server_process_supervisor import CodexProcessSupport

    command = CodexProcessSupport.resolve_command(binary)
    paths = {Path(part).resolve() for part in command if Path(part).is_file()}
    for path in tuple(paths):
        if path.name == "codex.js":
            paths.update(path.parents[2].glob("codex-*/vendor/*/bin/codex.exe"))
            paths.update(
                (path.parents[1] / "node_modules/@openai").glob("codex-*/vendor/*/bin/codex.exe")
            )
            paths.update((path.parents[1] / "vendor").glob("*/bin/codex.exe"))
    return {
        "requested": binary,
        "resolved_command": list(command),
        "artifacts": [
            {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in sorted(paths)
        ],
    }


ACCEPTANCE_SCENARIO_VERSION = "codex-compatibility-2"


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protocol-root", type=Path)
    parser.add_argument("--evidence-root", type=Path, default=root / "artifacts/codex-connection")
    arguments = parser.parse_args()
    required = {
        "initialize/initialized",
        "model/list",
        "effective config and requirements",
        "thread/start",
        "turn/start and real terminal events",
        "thread/read and product history adapter",
        "thread/turns/list",
        "thread/resume",
        "resume preserves effective permissions, model and provider",
        "real history change invalidates the prior product cursor",
        "cache invalidation rejects the prior product cursor",
        "real App Server restart and resume reject prior source_epoch cursor",
        "turn/steer and turn/interrupt terminal",
    }
    versions = []
    current_implementation_digest = implementation_digest()
    for manifest in AppServerManifestRegistry(arguments.protocol_root).load_manifests():
        if manifest.header.review_status != AppServerSchemaReviewStatus.APPROVED:
            continue
        version = manifest.header.codex_version
        version_required = set(required)
        if manifest.detail.history_strategy in {"turns_page", "items_page"}:
            version_required.add(
                "real product bounded history cache miss, continuation and UTF-8 content"
            )
        if manifest.detail.history_strategy == "items_page":
            version_required.add(
                "thread/items/list turn scope, independent cursors, asc/desc and empty boundary"
            )
        report = json.loads(
            (arguments.evidence_root / f"cli-{version}.json").read_text(encoding="utf-8")
        )
        if not (
            report.get("implementation_digest") == current_implementation_digest
            and report.get("scenario_version") == ACCEPTANCE_SCENARIO_VERSION
            and report.get("binary_provenance", {}).get("artifacts")
            and report.get("cleanup", {}).get("process_stopped") is True
            and report.get("cleanup", {}).get("thread_deleted") is True
            and report.get("model")
            and report.get("passed")
            and report.get("profile_verified")
            and report.get("version") == version
            and report.get("schema_digest") == manifest.detail.json_schema_bundle_sha256
            and version_required.issubset(report.get("checks", []))
        ):
            raise RuntimeError(f"CLI {version} lacks matching end-to-end compatibility evidence.")
        for suffix, cases in (
            (
                "",
                (
                    ("file_change", "accept"),
                    ("file_change", "decline"),
                    ("file_change", "cancel"),
                    ("permissions", "decline"),
                ),
            ),
            (
                "-extra",
                (
                    ("permissions", "accept"),
                    ("command", "accept"),
                    ("command", "decline"),
                    ("command", "cancel"),
                ),
            ),
        ):
            approval_report = json.loads(
                (arguments.evidence_root / f"approvals{suffix}-{version}.json").read_text(
                    encoding="utf-8"
                )
            )
            expected = {
                f"real {kind} {decision} HTTP decision, original RPC result and terminal cleanup"
                for kind, decision in cases
            }
            passed = {
                item["name"]
                for item in approval_report.get("scenarios", [])
                if item.get("passed") is True
            }
            if not (
                approval_report.get("passed") is True
                and approval_report.get("scenario_version") == ACCEPTANCE_SCENARIO_VERSION
                and approval_report.get("binary_provenance", {}).get("artifacts")
                and approval_report.get("cleanup", {}).get("process_stopped") is True
                and approval_report.get("model")
                and approval_report.get("cli_version") == version
                and approval_report.get("schema_digest")
                == manifest.detail.json_schema_bundle_sha256
                and approval_report.get("implementation_digest") == current_implementation_digest
                and expected.issubset(passed)
            ):
                raise RuntimeError(
                    f"CLI {version} lacks matching product approval evidence ({suffix or 'core'})."
                )
        versions.append(version)
    if not versions:
        raise RuntimeError("No reviewed CLI profiles.")
    print(json.dumps({"verified_versions": versions}))


if __name__ == "__main__":
    main()
