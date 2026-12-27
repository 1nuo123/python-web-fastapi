"""发布门：档案完整性与目标版本真实 CLI 验收必须共同通过。"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from src.infrastructure.codex_agent.app_server_manifest_registry import AppServerManifestRegistry


def implementation_digest(protocol_root: Path | None = None) -> str:
    """协议证据只绑定实际契约及适配实现。"""
    root = Path(__file__).resolve().parents[2]
    paths = [
        root / name
        for name in (
            "protocol/codex_app_server/used_protocol_contract.json",
            "src/core/codex_contract/app_server_used_contract.py",
            "src/core/codex_contract/app_server_schema_manifest_contract.py",
            "src/infrastructure/codex_agent/app_server_contract_evaluator.py",
            "src/infrastructure/codex_agent/app_server_protocol_adapter.py",
            "src/infrastructure/codex_agent/app_server_approval_protocol_probe.py",
        )
    ]
    if protocol_root is not None:
        paths[0] = protocol_root / "used_protocol_contract.json"
    digest = hashlib.sha256()
    for path in paths:
        name = (
            "protocol/codex_app_server/used_protocol_contract.json"
            if path.name == "used_protocol_contract.json"
            else path.relative_to(root).as_posix()
        )
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(path.read_text(encoding="utf-8").replace("\r\n", "\n").encode())
        digest.update(b"\0")
    return digest.hexdigest()


def binary_evidence(binary: str) -> dict[str, object]:
    """Record the resolved launcher and native artifact, without reading host credentials."""
    from src.infrastructure.codex_agent.app_server_process_supervisor import CodexProcessSupport

    command = CodexProcessSupport.resolve_command(binary)
    paths = CodexProcessSupport.command_files(command)
    return {
        "requested": binary,
        "resolved_command": list(command),
        "artifacts": [
            {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in sorted(paths)
        ],
    }


ACCEPTANCE_SCENARIO_VERSION = "codex-compatibility-3"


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
        "real product bounded history cache miss, continuation and UTF-8 content",
        "thread/items/list turn scope, independent cursors, asc/desc and empty boundary",
    }
    current_implementation_digest = implementation_digest(arguments.protocol_root)
    manifest = AppServerManifestRegistry(arguments.protocol_root).recommended_manifest()
    version = manifest.header.codex_version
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
        and required.issubset(report.get("checks", []))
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
            and approval_report.get("schema_digest") == manifest.detail.json_schema_bundle_sha256
            and approval_report.get("implementation_digest") == current_implementation_digest
            and expected.issubset(passed)
        ):
            raise RuntimeError(
                f"CLI {version} lacks matching product approval evidence ({suffix or 'core'})."
            )
    print(json.dumps({"verified_versions": [version]}))


if __name__ == "__main__":
    main()
