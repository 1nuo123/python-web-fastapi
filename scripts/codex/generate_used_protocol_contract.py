"""编译产品实际调用契约并用官方生成目录验证全部规则。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerDefaultCatalog,
    AppServerMethodEffect,
)
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerMethodName as M,
)
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerNotificationName as N,
)
from src.core.codex_contract.app_server_used_contract import (
    EVALUATOR_VERSION,
    UsedContractMethod,
    UsedProtocolContract,
)
from src.core.codex_contract.app_server_used_contract import (
    UsedContractCapabilityGroup as G,
)
from src.core.codex_contract.app_server_used_contract import (
    UsedContractPathRule as Rule,
)
from src.core.codex_contract.app_server_used_contract import (
    UsedContractVariant as Variant,
)
from src.core.codex_contract.host_contract import CodexApprovalPolicy, CodexSandboxMode
from src.core.codex_contract.product_command_contract import CodexProductCommandCatalog
from src.infrastructure.codex_agent.app_server_contract_evaluator import AppServerContractEvaluator

ROOT = Path(__file__).resolve().parents[2] / "protocol/codex_app_server"


def rules(paths: str) -> tuple[Rule, ...]:
    """? 标记可缺省或可空，= 后列出实际发送的枚举值，: 后为值类型。"""
    result = []
    for term in paths.split():
        field, _, enum = term.partition("=")
        path, _, kind = field.partition(":")
        optional = path.startswith("?")
        result.append(
            Rule(
                path=path.lstrip("?"),
                required=not optional,
                nullable_allowed=optional,
                enum_values_sent=tuple(enum.split("|")) if enum else (),
                value_types=tuple(kind.split("|")) if kind else (),
            )
        )
    return tuple(result)


def variant(path: str, value: str, fields: str = "") -> Variant:
    return Variant(
        name=f"{path}.{value}",
        discriminator_path=path,
        discriminator_value=value,
        required_paths=rules(f"{path}={value} {fields}"),
    )


def compile_methods(root: Path) -> tuple[UsedContractMethod, ...]:
    catalog = AppServerDefaultCatalog()
    names: dict[str, str] = {}
    for envelope_file in ("ClientRequest", "ServerRequest", "ServerNotification"):
        for row in json.loads((root / (envelope_file + ".json")).read_bytes())["oneOf"]:
            props = row["properties"]
            name = props["method"]["enum"][0]
            ref = props.get("params", {}).get("$ref")
            if ref:
                names[name] = ref.rsplit("/", 1)[1]
    files = {p.stem: p.relative_to(root).as_posix() for p in root.rglob("*.json")}

    security = f"approvalPolicy={'|'.join(CodexApprovalPolicy)} approvalsReviewer=user cwd:string model:string"
    thread = f"{security} sandbox={'|'.join(CodexSandboxMode)} config:object"
    text = "threadId:string clientUserMessageId:string"
    text_variant = variant(
        "input[].type", "text", "input[].text:string input[].text_elements:array"
    )
    sandbox = "sandboxPolicy.type"
    page = "threadId:string ?cursor:string limit:integer sortDirection=asc|desc"
    turn_item_paths = "items[].id:string items[].type:string"
    turn_fields = f"id:string status:string {turn_item_paths}"
    thread_fields = "id:string status.type:string cwd:string createdAt:integer updatedAt:integer"

    def under(prefix: str, fields: str) -> str:
        return " ".join(f"{prefix}.{field}" for field in fields.split())

    approval = "threadId:string turnId:string itemId:string"
    decisions = "decision=accept|decline|cancel|acceptForSession"
    amend = "decision.acceptWithExecpolicyAmendment.execpolicy_amendment[]:string"
    network = "decision.applyNetworkPolicyAmendment.network_policy_amendment"
    declaration: dict[M, tuple[G, str, str, tuple[Variant, ...]]] = {
        M.INITIALIZE: (
            G.CORE_READ,
            "clientInfo.name:string clientInfo.title:string clientInfo.version:string capabilities.experimentalApi:boolean capabilities.requestAttestation:boolean",
            "userAgent:string",
            (),
        ),
        M.THREAD_START: (G.WRITE_CORE, thread, under("thread", thread_fields), ()),
        M.THREAD_RESUME: (
            G.WRITE_CORE,
            thread + " threadId:string",
            under("thread", thread_fields),
            (),
        ),
        M.TURN_START: (
            G.WRITE_CORE,
            f"{text} {security} effort:string|null",
            "turn.id:string turn.status:string",
            (
                text_variant,
                variant(sandbox, "readOnly", "sandboxPolicy.networkAccess:boolean"),
                variant(
                    sandbox,
                    "workspaceWrite",
                    "sandboxPolicy.writableRoots[]:string sandboxPolicy.networkAccess:boolean sandboxPolicy.excludeSlashTmp:boolean sandboxPolicy.excludeTmpdirEnvVar:boolean",
                ),
                variant(sandbox, "dangerFullAccess"),
            ),
        ),
        M.TURN_INTERRUPT: (G.WRITE_CORE, "threadId:string turnId:string", "", ()),
        M.TURN_STEER: (
            G.OPTIONAL,
            text + " expectedTurnId:string",
            "turnId:string",
            (text_variant,),
        ),
        M.THREAD_COMPACT_START: (G.OPTIONAL, "threadId:string", "", ()),
        M.THREAD_NAME_SET: (G.OPTIONAL, "threadId:string name:string", "", ()),
        M.THREAD_ARCHIVE: (G.OPTIONAL, "threadId:string", "", ()),
        M.THREAD_UNARCHIVE: (G.OPTIONAL, "threadId:string", "", ()),
        M.THREAD_DELETE: (G.OPTIONAL, "threadId:string", "", ()),
        M.CONFIG_READ: (
            G.EXECUTION_SETTINGS,
            "cwd:string includeLayers:boolean",
            "config:object ?config.model:string ?config.model_reasoning_effort:string "
            "?config.sandbox_mode:string ?config.approval_policy:string|object "
            "?config.sandbox_workspace_write:object",
            (),
        ),
        M.CONFIG_REQUIREMENTS_READ: (
            G.EXECUTION_SETTINGS,
            "",
            "?requirements:object ?requirements.allowedSandboxModes:array "
            "?requirements.allowedApprovalPolicies:array",
            (),
        ),
        M.MODEL_LIST: (
            G.EXECUTION_SETTINGS,
            "?cursor:string limit:integer",
            "data[].model:string data[].supportedReasoningEfforts[].reasoningEffort:string "
            "data[].defaultReasoningEffort:string data[].isDefault:boolean data[].hidden:boolean "
            "?nextCursor:string",
            (),
        ),
        M.ACCOUNT_READ: (G.OPTIONAL, "?refreshToken:boolean", "?account", ()),
        M.THREAD_LIST: (
            G.CORE_READ,
            "cwd:string ?cursor:string ?limit:integer ?archived:boolean ?useStateDbOnly:boolean ?sortKey=recency_at ?sortDirection=desc",
            under("data[]", thread_fields) + " ?nextCursor:string",
            (),
        ),
        M.THREAD_READ: (
            G.CORE_READ,
            "threadId:string includeTurns:boolean",
            under("thread", thread_fields) + " " + under("thread.turns[]", turn_fields),
            (),
        ),
        M.THREAD_TURNS_LIST: (
            G.CORE_READ,
            page,
            under("data[]", turn_fields) + " ?nextCursor:string",
            (variant("itemsView", "full"), variant("itemsView", "notLoaded")),
        ),
        M.THREAD_ITEMS_LIST: (
            G.BOUNDED_CONTENT,
            "threadId:string turnId:string ?cursor:string limit:integer sortDirection=desc",
            "data[].turnId:string data[].item.id:string data[].item.type:string ?nextCursor:string",
            (),
        ),
        M.COMMAND_APPROVAL: (
            G.APPROVALS,
            "",
            approval,
            (
                *(variant("decision", value) for value in decisions.split("=")[1].split("|")),
                Variant(
                    name="acceptWithExecpolicyAmendment",
                    discriminator_path="decision",
                    discriminator_value="acceptWithExecpolicyAmendment",
                    required_paths=rules(amend),
                ),
                Variant(
                    name="applyNetworkPolicyAmendment",
                    discriminator_path="decision",
                    discriminator_value="applyNetworkPolicyAmendment",
                    required_paths=rules(f"{network}.action=allow|deny {network}.host:string"),
                ),
            ),
        ),
        M.FILE_CHANGE_APPROVAL: (G.APPROVALS, decisions, approval, ()),
        M.PERMISSIONS_APPROVAL: (
            G.APPROVALS,
            "permissions:object ?permissions.fileSystem:object|null "
            "?permissions.network:object|null scope=turn|session",
            approval
            + " permissions:object ?permissions.fileSystem:object ?permissions.network:object",
            (),
        ),
    }
    turn = "threadId:string turn.id:string turn.status:string"
    item = "threadId:string turnId:string item.id:string item.type:string"
    delta = "threadId:string turnId:string itemId:string delta:string"
    notices = {
        N.SERVER_REQUEST_RESOLVED: "threadId:string requestId:string|integer",
        N.THREAD_STARTED: under("thread", thread_fields),
        N.THREAD_STATUS_CHANGED: "threadId:string status.type:string",
        N.THREAD_NAME_UPDATED: "threadId:string ?threadName:string",
        N.THREAD_SETTINGS_UPDATED: "threadId:string threadSettings",
        N.THREAD_ARCHIVED: "threadId:string",
        N.THREAD_UNARCHIVED: "threadId:string",
        N.TURN_STARTED: turn,
        N.TURN_COMPLETED: turn,
        N.ITEM_STARTED: item,
        N.ITEM_COMPLETED: item,
        N.AGENT_MESSAGE_DELTA: delta,
        N.COMMAND_OUTPUT_DELTA: delta,
        N.FILE_OUTPUT_DELTA: delta,
        N.FILE_PATCH_UPDATED: "threadId:string turnId:string itemId:string changes[]",
        N.TURN_PLAN_UPDATED: "threadId:string turnId:string plan[].step:string plan[].status:string",
        N.TURN_DIFF_UPDATED: "threadId:string turnId:string diff:string",
        N.ACCOUNT_RATE_LIMITS_UPDATED: "rateLimits:object",
        N.REMOTE_CONTROL_STATUS_CHANGED: "status",
        N.MCP_SERVER_STARTUP_STATUS_UPDATED: "name:string status",
        N.WARNING: "message:string",
        N.GUARDIAN_WARNING: "message:string threadId:string",
        N.CONFIG_WARNING: "summary:string",
        N.DEPRECATION_NOTICE: "summary:string",
        N.ERROR: "threadId:string turnId:string error.message:string willRetry:boolean",
    }
    methods = []
    exposed = {
        item.app_server_method: item.command.value
        for item in CodexProductCommandCatalog().build()
        if item.app_server_method is not None
    }
    for policy in catalog.build_method_catalog():
        name = policy.method
        group, sent, received, variants = declaration[name]
        capability = group.value
        if group == G.OPTIONAL:
            capability = exposed.get(name, name.replace("/", "."))
        params = names.get(name)
        response = (
            params.removesuffix("Params") + "Response"
            if params
            else "ConfigRequirementsReadResponse"
        )
        methods.append(
            UsedContractMethod(
                method=name,
                kind="server_request"
                if policy.effect == AppServerMethodEffect.SERVER_REQUEST
                else "request",
                capability_group=group,
                capability_id=capability,
                effect=policy.effect,
                idempotent=policy.idempotent,
                retry_on_overload=policy.retry_on_overload,
                ordering_barrier=policy.ordering_barrier,
                params_schema_file=files[params] if params else None,
                response_schema_file=files[response],
                request_rules=rules(sent),
                request_variants=variants,
                response_rules=rules(received),
            )
        )
    missing = exposed.keys() - {item.method for item in methods}
    if missing:
        raise ValueError(f"产品命令缺少 App Server 契约 {sorted(missing)}")
    for notice in catalog.build_notification_catalog():
        methods.append(
            UsedContractMethod(
                method=notice,
                kind="notification",
                capability_group=G.NOTIFICATIONS,
                capability_id=G.NOTIFICATIONS,
                effect="notification",
                idempotent=False,
                retry_on_overload=False,
                ordering_barrier=False,
                params_schema_file=files[names[notice]],
                response_schema_file=None,
                request_rules=(),
                request_variants=(),
                response_rules=rules(notices[notice]),
            )
        )
    return tuple(methods)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema-root", type=Path)
    parser.add_argument("--out", type=Path, default=ROOT / "used_protocol_contract.json")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    version = json.loads((ROOT / "release.json").read_bytes())["baseline_codex_version"]
    contract = UsedProtocolContract(
        schema_version=1,
        evaluator_version=EVALUATOR_VERSION,
        contract_digest="0" * 64,
        baseline_codex_version=version,
        previous_contract_digests=(),
        methods=compile_methods(ROOT / version / "json-schema"),
    )
    contract = contract.model_copy(update={"contract_digest": contract.digest()})
    if args.out.exists():
        old = UsedProtocolContract.model_validate_json(args.out.read_bytes())
        if old.contract_digest != old.digest():
            raise ValueError("上一代契约摘要无效。")
        previous = (
            (old.contract_digest,)
            if old.contract_digest != contract.contract_digest
            else old.previous_contract_digests
        )
        contract = contract.model_copy(update={"previous_contract_digests": previous})
        if args.check and contract != old:
            raise SystemExit("产品契约有变更，请重新生成。")
    elif args.check:
        raise SystemExit("产品契约未生成。")
    evaluation = AppServerContractEvaluator(contract).evaluate_schema_dir(
        args.schema_root or ROOT / version, version
    )
    if evaluation.degradation_reasons:
        raise SystemExit("\n".join(evaluation.degradation_reasons))
    if not args.check:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=args.out.parent, delete=False) as tmp:
            tmp.write((contract.model_dump_json(indent=2) + "\n").encode())
        try:
            os.replace(tmp.name, args.out)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    print(f"PASS {len(contract.methods)} methods {contract.contract_digest}")


if __name__ == "__main__":
    main()
