"""隔离项目中的真实 CLI 执行矩阵；不读取或修改主机认证和配置。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import traceback
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.codex.acceptance._support import acceptance_temp_state_dir
from src.core.codex_contract.app_server_jsonrpc_contract import AppServerRpcError
from src.core.codex_contract.workspace_contract import ProjectExecutionOverrides
from src.domain.codex.agent_command_policy import AgentCommandPolicy
from src.infrastructure.codex_agent.agent_configuration import AgentWorkspaceSettings
from src.infrastructure.codex_agent.agent_workspace_registry import AgentWorkspaceRegistry
from src.infrastructure.codex_agent.app_server_process_supervisor import AppServerProcessSupervisor
from src.infrastructure.codex_agent.app_server_protocol_adapter import AppServerProtocolAdapter
from src.infrastructure.codex_agent.project_execution_settings import ProjectExecutionSettings

ROOT = Path(__file__).resolve().parents[3]


def exception_details(error):
    chain, seen = [], set()
    while error is not None and id(error) not in seen and len(chain) < 6:
        seen.add(id(error))
        chain.append(
            {
                "type": type(error).__name__,
                "message": str(error)[:1600],
                "frames": [
                    {
                        "file": Path(frame.filename).name,
                        "function": frame.name,
                        "line": frame.lineno,
                    }
                    for frame in traceback.extract_tb(error.__traceback__)[-8:]
                ],
            }
        )
        error = error.__cause__ or error.__context__
    return chain


async def run(binary: str, output: Path, protocol_root: Path | None = None) -> None:
    report = {
        "started_at": datetime.now(UTC).isoformat(),
        "binary": binary,
        "checks": [],
        "passed": False,
    }
    from scripts.codex.acceptance.cli_history import (
        capture_window,
        require_stale_window,
        verify_history,
    )
    from scripts.codex.verify_compatibility_release import (
        ACCEPTANCE_SCENARIO_VERSION,
        binary_evidence,
        implementation_digest,
    )
    from src.infrastructure.codex_agent.app_server_manifest_registry import (
        AppServerManifestRegistry,
    )

    report["implementation_digest"] = implementation_digest(protocol_root)
    report["binary_provenance"] = binary_evidence(binary)
    report["scenario_version"] = ACCEPTANCE_SCENARIO_VERSION
    report["cleanup"] = {"thread_deleted": False, "process_stopped": False}
    source_text = (
        "Acceptance payload: "
        + "中文🙂\\\n" * 750
        + "\nThis is an isolated compatibility acceptance. Run exactly one PowerShell shell command: Write-Output 'codex-compatibility-probe'. Do not read or modify any file, do not access network. Then reply exactly CODEX_ACCEPTANCE_OK."
    )
    completed = asyncio.Event()
    item_started = asyncio.Event()
    registry = AppServerManifestRegistry(protocol_root)
    adapter = None
    terminal = None
    observed = set()
    failures = []
    approvals = []
    thread_id = None

    async def notification(method, params):
        nonlocal terminal
        observed.add(method)
        if method == "item/started":
            item_started.set()
        if adapter is None:
            return
        adapted = adapter.adapt_notification(method=method, params=params)
        if (
            method in {"turn/started", "turn/completed", "item/started", "item/completed"}
            and adapted.notification is None
        ):
            failures.append(method)
        if method == "turn/completed":
            terminal = params["turn"]
            completed.set()

    async def request(request_id, method, params):
        approvals.append(method)
        # The exercise requests a shell read only. No unknown permission or file write is approved.
        if method == "item/commandExecution/requestApproval" and isinstance(params, dict):
            command = str(params.get("command", ""))
            if "codex-compatibility-probe" in command and not any(
                token in command.lower()
                for token in (
                    "remove-",
                    "del ",
                    "curl",
                    "invoke-",
                    "set-content",
                    "out-file",
                    ";",
                    "&&",
                    "|",
                )
            ):
                await supervisor.handle.client.reply(request_id, {"decision": "accept"})
                return
        await supervisor.handle.client.reply_error(
            request_id, code=-32601, message="Acceptance does not authorize this request."
        )

    async def warning(*args):
        return None

    supervisor = AppServerProcessSupervisor(
        codex_binary=binary,
        manifest_registry=registry,
        max_line_bytes=8 * 1024 * 1024,
        notification_handler=notification,
        request_handler=request,
        warning_handler=warning,
        logger=logging.getLogger("cli-acceptance"),
    )
    with acceptance_temp_state_dir(prefix="codex-compatibility-") as state_dir:
        directory = str(state_dir)
        workspace = AgentWorkspaceSettings(
            key="acceptance",
            display_name="CLI compatibility acceptance",
            root=state_dir,
            allow_write=True,
        )
        project_settings = ProjectExecutionSettings(state_dir / "agent.toml")
        command_policy = AgentCommandPolicy(AgentWorkspaceRegistry([workspace.to_definition()]))

        async def thread_parameters(command_type, client, model, thread_id=None, provider=None):
            # Match AgentCommandExecutor: local command policy first, current project
            # settings second. resolve_workspace reads CLI configuration/requirements
            # without writing a host or acceptance configuration file.
            request = command_policy.build_request(
                command_type=command_type,
                params={
                    "workspace_key": workspace.key,
                    **({"threadId": thread_id} if thread_id else {}),
                },
            )
            effective = await project_settings.resolve_workspace(
                workspace,
                client,
                ProjectExecutionOverrides(model=model, permission_mode="restricted"),
            )
            request.params.update(
                project_settings.build_parameters(request.method, effective, directory)
            )
            if provider is not None:
                request.params["modelProvider"] = provider
            return request.params

        try:
            handle = await supervisor.start()
            adapter = AppServerProtocolAdapter(
                codex_version=handle.codex_version, manifest_registry=registry
            )
            report["stage"] = "initialize"
            report["version"] = handle.codex_version
            report["schema_digest"] = handle.schema_digest
            report["profile_verified"] = supervisor.evaluation.state.value == "compatible"
            report["checks"].append("initialize/initialized")
            client = handle.client
            report["stage"] = "model_list"
            models = await client.request("model/list", {}, timeout_seconds=20)
            assert isinstance(models, dict) and isinstance(models.get("data"), list), (
                "model/list did not return a data array"
            )
            report["checks"].append("model/list")
            report["model"] = next(item["model"] for item in models["data"] if item["isDefault"])
            report["stage"] = "configuration"
            configuration = await client.request(
                "config/read", {"cwd": directory, "includeLayers": False}, timeout_seconds=20
            )
            assert isinstance(configuration, dict) and isinstance(
                configuration.get("config"), dict
            ), "config/read did not return config object"
            requirements = await client.request("configRequirements/read", None, timeout_seconds=20)
            assert isinstance(requirements, dict), "configRequirements/read did not return object"
            report["checks"].append("effective config and requirements")
            report["stage"] = "thread_start"
            start_parameters = await thread_parameters("thread.start", client, report["model"])
            thread = await client.request(
                "thread/start",
                {
                    **start_parameters,
                    "developerInstructions": (
                        "This is a single-tool compatibility check in a temporary directory. "
                        "Perform only the requested action directly. Do not delegate, plan, "
                        "inspect the environment or call unrelated tools."
                    ),
                },
                timeout_seconds=30,
            )
            thread_id = thread["thread"]["id"]
            report["model"] = thread["model"]
            effective_keys = (
                "approvalPolicy",
                "approvalsReviewer",
                "sandbox",
                "model",
                "modelProvider",
            )
            initial_effective = {key: thread[key] for key in effective_keys}
            report["effective_permissions"] = {
                "approval_policy": thread["approvalPolicy"],
                "reviewer": thread["approvalsReviewer"],
                "sandbox_type": thread["sandbox"].get("type"),
                "model": thread["model"],
                "provider": thread["modelProvider"],
            }
            report["thread_id"] = thread_id
            report["workspace"] = directory
            report["checks"].append("thread/start")
            await client.request(
                "thread/name/set",
                {"threadId": thread_id, "name": "Codex compatibility acceptance"},
                timeout_seconds=15,
            )
            report["stage"] = "first_turn"
            await client.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "effort": "low",
                    "input": [
                        {
                            "type": "text",
                            "text": source_text,
                            "text_elements": [],
                        }
                    ],
                },
                timeout_seconds=30,
            )
            await asyncio.wait_for(completed.wait(), 180)
            assert terminal is not None and terminal.get("status") == "completed", (
                f"First turn did not complete: status={terminal.get('status') if terminal else None}"
            )
            assert not failures, failures
            report["checks"].append("turn/start and real terminal events")
            history = await client.request(
                "thread/read", {"threadId": thread_id, "includeTurns": True}, timeout_seconds=30
            )
            adapter.adapt_thread_read_result(history)
            assert "CODEX_ACCEPTANCE_OK" in json.dumps(history), (
                "Missing persisted assistant output"
            )
            report["checks"].append("thread/read and product history adapter")
            pages = await client.request(
                "thread/turns/list", {"threadId": thread_id, "limit": 1}, timeout_seconds=20
            )
            assert isinstance(pages, dict) and pages.get("data"), "Missing turn history page"
            report["checks"].append("thread/turns/list")
            report["stage"] = "resume_permissions"
            resumed = await client.request(
                "thread/resume",
                await thread_parameters(
                    "thread.resume", client, report["model"], thread_id, thread["modelProvider"]
                ),
                timeout_seconds=20,
            )
            changed = [key for key in effective_keys if resumed.get(key) != initial_effective[key]]
            assert not changed, f"Resume changed effective configuration fields: {changed}"
            report["checks"].extend(
                ["thread/resume", "resume preserves effective permissions, model and provider"]
            )
            report["stage"] = "history.before_real_change"
            previous_window = await capture_window(
                client,
                thread_id=thread_id,
                strategy=handle.profile.detail.history_strategy,
                source_epoch=handle.instance_id,
            )
            completed.clear()
            item_started.clear()
            report["stage"] = "steer_interrupt"
            running = await client.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "input": [
                        {
                            "type": "text",
                            "text": "Run exactly Start-Sleep -Seconds 30 in PowerShell. Do not read or write any files. Then reply codex-compatibility-probe.",
                            "text_elements": [],
                        }
                    ],
                },
                timeout_seconds=30,
            )
            turn_id = running["turn"]["id"]
            await asyncio.wait_for(item_started.wait(), 40)
            await asyncio.sleep(0.2)
            await client.request(
                "turn/steer",
                {
                    "threadId": thread_id,
                    "expectedTurnId": turn_id,
                    "input": [
                        {
                            "type": "text",
                            "text": "Continue counting without tools.",
                            "text_elements": [],
                        }
                    ],
                },
                timeout_seconds=20,
            )
            await client.request(
                "turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout_seconds=20
            )
            await asyncio.wait_for(completed.wait(), 30)
            assert terminal["status"] == "interrupted", (
                f"Interrupt did not reach interrupted terminal: id={terminal.get('id')}, status={terminal.get('status')}"
            )
            report["checks"].append("turn/steer and turn/interrupt terminal")
            assert handle.profile is not None, "Actual CLI lacks reviewed profile"
            old_window = await verify_history(
                client,
                thread_id=thread_id,
                strategy=handle.profile.detail.history_strategy,
                source_text=source_text,
                report=report,
                source_epoch=handle.instance_id,
                previous_window=previous_window,
            )
            report["stage"] = "app_server_restart_and_resume"
            original_instance = handle.instance_id
            await supervisor.stop()
            restarted = await supervisor.start()
            assert restarted.instance_id != original_instance, (
                "App Server restart reused the old instance identity"
            )
            assert restarted.profile is not None, "Restarted App Server lost reviewed profile"
            client = restarted.client
            adapter = AppServerProtocolAdapter(
                codex_version=restarted.codex_version, manifest_registry=registry
            )
            resumed = await client.request(
                "thread/resume",
                await thread_parameters(
                    "thread.resume", client, report["model"], thread_id, thread["modelProvider"]
                ),
                timeout_seconds=20,
            )
            changed = [key for key in effective_keys if resumed.get(key) != initial_effective[key]]
            assert not changed, f"Restart/resume changed effective configuration fields: {changed}"
            await require_stale_window(
                client,
                thread_id=thread_id,
                strategy=restarted.profile.detail.history_strategy,
                source_epoch=restarted.instance_id,
                window=old_window,
                reason="a real App Server restart changed source_epoch",
            )
            report["source_epochs"] = {"before": original_instance, "after": restarted.instance_id}
            report["checks"].append(
                "real App Server restart and resume reject prior source_epoch cursor"
            )
            report["stage"] = "completed"
            report["passed"] = True
        except BaseException as exc:
            report["terminal_at_failure"] = (
                {
                    key: terminal.get(key)
                    for key in ("id", "status", "startedAt", "completedAt", "durationMs")
                }
                if terminal
                else None
            )
            report["error"] = f"{type(exc).__name__}: {str(exc)[:800]}"
            report["error_chain"] = exception_details(exc)
        finally:
            if thread_id is not None:
                cleanup_operation = str(uuid4())
                report["cleanup"]["request"] = {
                    "method": "thread/delete",
                    "thread_id": thread_id,
                    "operation_id": cleanup_operation,
                }
                try:
                    await supervisor.handle.client.request(
                        "thread/delete",
                        {"threadId": thread_id},
                        timeout_seconds=60,
                        operation_id=cleanup_operation,
                    )
                    report["checks"].append("thread/delete acceptance-only history")
                    report["cleanup"]["thread_deleted"] = True
                except Exception as exc:
                    report["cleanup_error"] = exception_details(exc)
                    report["cleanup"]["reader_running"] = supervisor.handle.client.running
                    report["cleanup"]["process_returncode"] = supervisor.handle.process.returncode
                    # Observe the original result before considering any further mutation.
                    try:
                        await supervisor.handle.client.request(
                            "thread/read",
                            {"threadId": thread_id, "includeTurns": False},
                            timeout_seconds=15,
                        )
                        report["cleanup"]["reconciliation"] = "thread_still_present"
                    except AppServerRpcError as lookup:
                        text = lookup.error.message.lower()
                        if lookup.error.code == -32600 and (
                            "not found" in text or "does not exist" in text
                        ):
                            report["cleanup"]["thread_deleted"] = True
                            report["cleanup"]["reconciliation"] = "thread_read_confirms_absent"
                        else:
                            report["cleanup"]["reconciliation_error"] = exception_details(lookup)
                    except Exception as lookup:
                        report["cleanup"]["reconciliation_error"] = exception_details(lookup)
                    if not report["cleanup"]["thread_deleted"]:
                        report["passed"] = False
            await supervisor.stop()
            report["cleanup"]["process_stopped"] = supervisor.current_handle is None
            report["notifications"] = sorted(observed)
            report["approval_methods"] = approvals
            report["completed_at"] = datetime.now(UTC).isoformat()
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-bin", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--protocol-root", type=Path)
    args = parser.parse_args()
    asyncio.run(run(args.codex_bin, args.output, args.protocol_root))
