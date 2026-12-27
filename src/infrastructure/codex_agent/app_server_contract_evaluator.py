"""按产品消费的路径检查 JSON Schema。只在已验证的能力内开放 RPC。"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from enum import StrEnum
from itertools import product
from pathlib import Path, PurePosixPath
from typing import Any

from src.core.codex_contract.app_server_used_contract import (
    EVALUATOR_VERSION,
    AppServerContractEvaluation,
    CodexCompatibilityState,
    UsedContractMethod,
    UsedContractVariant,
    UsedProtocolContract,
)
from src.core.codex_contract.app_server_used_contract import (
    UsedContractPathRule as Rule,
)
from src.domain.codex.codex_compatibility_policy import CodexCompatibilityPolicy
from src.infrastructure.codex_agent.app_server_manifest_registry import AppServerManifestRegistry

MAX_FILES = 1024
MAX_TOTAL_BYTES = 64 << 20
MAX_FILE_BYTES = 8 << 20
MAX_DEPTH = 96
MAX_BRANCHES = 512
Schema = dict[str, Any]


class ContractCheckOutcome(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    UNCERTAIN = "uncertain"


class SchemaBoundsExceeded(ValueError):
    pass


class _Unknown(ValueError):
    pass


def bounded_schema_files(root: Path) -> list[Path]:
    files: list[Path] = []
    size = 0
    pending = [root]
    directories = 0
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise SchemaBoundsExceeded
                if entry.is_dir(follow_symlinks=False):
                    directories += 1
                    if directories > MAX_FILES:
                        raise SchemaBoundsExceeded
                    pending.append(Path(entry.path))
                    continue
                length = entry.stat(follow_symlinks=False).st_size
                size += length
                if len(files) >= MAX_FILES or size > MAX_TOTAL_BYTES or length > MAX_FILE_BYTES:
                    raise SchemaBoundsExceeded
                files.append(Path(entry.path))
    return files


class _Schemas:
    def __init__(self, root: Path) -> None:
        self.docs: dict[str, Schema] = {}
        self.source: dict[int, str] = {}
        self._expansions = 0
        for path in bounded_schema_files(root):
            if path.suffix != ".json":
                continue
            name = path.relative_to(root).as_posix()
            try:
                doc = json.loads(path.read_bytes())
            except RecursionError as exc:
                raise SchemaBoundsExceeded from exc
            except (UnicodeError, ValueError):
                continue
            self._record(doc, name, 0)
            if isinstance(doc, dict):
                self.docs[name] = doc

    def _record(self, value: object, name: str, depth: int) -> None:
        if depth > MAX_DEPTH:
            raise SchemaBoundsExceeded
        if isinstance(value, dict):
            self.source[id(value)] = name
            for child in value.values():
                self._record(child, name, depth + 1)
        if isinstance(value, list):
            for child in value:
                self._record(child, name, depth + 1)

    def _resolve(self, schema: Schema) -> Schema:
        file, _, fragment = schema["$ref"].partition("#")
        current = self.source[id(schema)]
        if file and (".." in PurePosixPath(file).parts or ":" in file or "\\" in file):
            raise _Unknown
        name = (PurePosixPath(current).parent / file).as_posix() if file else current
        result = self.docs[name]
        if fragment:
            if not fragment.startswith(("/definitions/", "/$defs/")):
                raise _Unknown
            for key in fragment[1:].split("/"):
                result = result[key.replace("~1", "/").replace("~0", "~")]
        return result

    def _merge(self, left: Schema, right: Schema) -> Schema:
        merged = {**left, **right}
        merged["required"] = set(left.get("required", ())) | set(right.get("required", ()))
        props = dict(left.get("properties", {}))
        for key, value in right.get("properties", {}).items():
            props[key] = {"allOf": [props[key], value]} if key in props else value
        if props:
            merged["properties"] = props
        if "type" in left and "type" in right:
            merged["type"] = sorted(_types(left) & _types(right))
            if not merged["type"]:
                raise _Unknown
        if "items" in left and "items" in right:
            merged["items"] = {"allOf": [left["items"], right["items"]]}
        if "enum" in left and "enum" in right:
            merged["enum"] = [v for v in left["enum"] if v in right["enum"]]
            if not merged["enum"]:
                raise _Unknown
        if "const" in left and "const" in right and left["const"] != right["const"]:
            raise _Unknown
        if "const" in merged and "enum" in merged:
            if merged["const"] not in merged["enum"]:
                raise _Unknown
            merged["enum"] = [merged["const"]]
        for closed, other in ((left, right), (right, left)):
            if closed.get("additionalProperties") is False and (
                other.get("properties", {}).keys() - closed.get("properties", {}).keys()
            ):
                raise _Unknown
        return merged

    def branches(self, schema: Schema, depth: int = 0) -> list[Schema]:
        self._expansions += 1
        if (
            depth > MAX_DEPTH
            or self._expansions > MAX_BRANCHES * MAX_DEPTH
            or not isinstance(schema, dict)
        ):
            raise _Unknown
        if schema.keys() & {
            "if",
            "then",
            "else",
            "$dynamicRef",
            "dependentSchemas",
            "not",
            "dependencies",
            "dependentRequired",
            "unevaluatedProperties",
            "prefixItems",
            "contains",
        }:
            raise _Unknown
        if not schema.keys() & {"$ref", "allOf", "oneOf", "anyOf"}:
            return [schema]
        base = {k: v for k, v in schema.items() if k not in ("$ref", "anyOf", "oneOf", "allOf")}
        result = [base]
        intersections = list(schema.get("allOf", []))
        if "$ref" in schema:
            intersections.append(self._resolve(schema))
        for union in ("oneOf", "anyOf"):
            if union in schema:
                groups: list[Schema] = []
                for item in schema[union]:
                    groups.extend(self.branches(item, depth + 1))
                    if len(groups) * len(result) > MAX_BRANCHES:
                        raise _Unknown
                result = [self._merge(a, b) for a in result for b in groups]
        for sub in intersections:
            branches = self.branches(sub, depth + 1)
            if len(branches) * len(result) > MAX_BRANCHES:
                raise _Unknown
            result = [self._merge(a, b) for a in result for b in branches]
        if not result:
            raise _Unknown
        return result

    def envelope(self, method: UsedContractMethod) -> Schema | None:
        self._expansions = 0
        file = {
            "request": "ClientRequest.json",
            "server_request": "ServerRequest.json",
            "notification": "ServerNotification.json",
        }[method.kind]
        # 先按 method 判别再展开目标分支，未使用的 RPC 不影响已知方法。
        doc = self.docs[file]
        union = next((key for key in ("oneOf", "anyOf") if key in doc), None)
        if union is not None:
            candidates = []
            for row in doc[union]:
                selector = row.get("properties", {}).get("method", {})
                values = selector.get("enum", [selector.get("const")])
                if ("enum" in selector or "const" in selector) and method.method not in values:
                    continue
                candidates.append(row)
            if not candidates:
                return None
            narrowed = {**doc, union: candidates}
            if "$ref" in narrowed:
                self.source[id(narrowed)] = file
            doc = narrowed
        result = None
        for row in self.branches(doc):
            props = row.get("properties", {})
            if "method" not in props:
                continue
            if any(
                method.method in value.get("enum", (value.get("const"),))
                for value in self.branches(props["method"])
            ):
                if result is not None:
                    raise _Unknown
                result = row
        return result

    def check(
        self, schema: Schema, rules: tuple[Rule, ...], *, sending: bool, prefix: str = ""
    ) -> str | None:
        """发送方需要一支能够同时表达全部字段，接收方必须能消费每一支。"""
        branches = self.branches(schema)
        failure = prefix or "$"
        for branch in branches:
            types = _types(branch)
            if not sending and types != {"object"}:
                return prefix or "$"
            if "object" not in types:
                if sending:
                    continue
                return prefix or "$"
            children: dict[str, list[Rule]] = {}
            for rule in rules:
                key, _, rest = rule.path.partition(".")
                children.setdefault(key, []).append(rule.model_copy(update={"path": rest}))
            keys = {
                key.removesuffix("[]")
                for key, group in children.items()
                if any(rule.required for rule in group)
            }
            required = set(branch.get("required", ()))
            if sending and required - keys:
                failure = prefix + sorted(required - keys)[0]
                continue
            props = branch.get("properties", {})
            missing = ""
            for key, group in children.items():
                attr = key.removesuffix("[]")
                full = prefix + key
                if attr not in props and branch.get("patternProperties"):
                    raise _Unknown
                if attr not in props or (
                    not sending and attr not in required and any(r.required for r in group)
                ):
                    missing = full
                    break
                subs = self.branches(props[attr])
                if key.endswith("[]"):
                    if not sending and any(_types(b) != {"array"} for b in subs):
                        missing = full
                        break
                    arrays = [b for b in subs if "array" in _types(b)]
                    if not arrays or (not sending and len(arrays) != len(subs)):
                        missing = full
                        break
                    subs = [child for b in arrays for child in self.branches(b["items"])]
                leaves = [r for r in group if not r.path]
                for leaf in leaves:
                    if not self._leaf(subs, leaf, sending):
                        missing = full
                        break
                if missing:
                    break
                nested = tuple(r for r in group if r.path)
                if nested:
                    if not sending and all(r.nullable_allowed for r in group):
                        # 可空的父对象只在非空分支检查其内部字段。
                        subs = [
                            {**sub, "type": sorted(_types(sub) - {"null"})}
                            for sub in subs
                            if _types(sub) - {"null"}
                        ]
                    missing = (
                        self.check({"anyOf": subs}, nested, sending=sending, prefix=full + ".")
                        or ""
                    )
                    if missing:
                        break
            if not missing:
                if sending:
                    return None
            elif not sending:
                return missing
            else:
                failure = missing
        return failure if sending else None

    @staticmethod
    def _leaf(branches: list[Schema], rule: Rule, sending: bool) -> bool:
        if rule.enum_values_sent:
            for value in rule.enum_values_sent:
                if not any(
                    "string" in _types(b) and value in b.get("enum", (b.get("const"),))
                    for b in branches
                ):
                    return False
            return True
        if sending:
            accepted = {
                kind
                for branch in branches
                for kind in _types(branch)
                if kind != "object" or not branch.get("required")
                if "const" not in branch and "enum" not in branch
            }
            if not rule.value_types:
                return bool(accepted - {"null"})
            return accepted.issuperset(rule.value_types)
        for branch in branches:
            types = _types(branch)
            if not rule.nullable_allowed and "null" in types:
                return False
            if rule.value_types and types - {"null"} - set(rule.value_types):
                return False
        return bool(branches)


def _types(schema: Schema) -> set[str]:
    types = schema.get("type")
    if types:
        allowed = {types} if isinstance(types, str) else set(types)
    elif "properties" in schema:
        allowed = {"object"}
    elif "enum" not in schema and "const" not in schema:
        raise _Unknown
    else:
        allowed = set()
    if "enum" in schema or "const" in schema:
        by_type = {
            type(None): "null",
            str: "string",
            int: "integer",
            float: "number",
            bool: "boolean",
            list: "array",
            dict: "object",
        }
        values = schema.get("enum", [schema.get("const")])
        if "const" in schema:
            if schema["const"] not in values:
                raise _Unknown
            values = [schema["const"]]
        enum_types = {by_type[type(v)] for v in values}
        allowed = allowed & enum_types if allowed else enum_types
    if not allowed:
        raise _Unknown
    return allowed


def _variants(method: UsedContractMethod) -> list[tuple[Rule, ...]]:
    alternatives: dict[str, list[UsedContractVariant]] = {}
    for variant in method.request_variants:
        alternatives.setdefault(variant.discriminator_path, []).append(variant)
    return [
        method.request_rules
        + tuple(rule for variant in selected for rule in variant.required_paths)
        for selected in product(*alternatives.values())
    ]


def _check_method(
    schemas: _Schemas, method: UsedContractMethod
) -> tuple[ContractCheckOutcome, str]:
    try:
        envelope = schemas.envelope(method)
        if envelope is None:
            return ContractCheckOutcome.FAIL, "method_missing"
        if _types(envelope) != {"object"}:
            return ContractCheckOutcome.FAIL, "envelope_type"
        props = envelope.get("properties", {})
        if "params" not in props:
            return ContractCheckOutcome.FAIL, "params_missing"
        sending_request = method.kind == "request"
        required = set(envelope.get("required", ()))
        if sending_request:
            if envelope.get("additionalProperties") is False and "jsonrpc" not in props:
                return ContractCheckOutcome.FAIL, "jsonrpc_forbidden"
            if required - {"id", "method", "params", "jsonrpc"}:
                return ContractCheckOutcome.FAIL, "envelope_required"
            if "id" not in props or not any(
                "integer" in _types(b) for b in schemas.branches(props["id"])
            ):
                return ContractCheckOutcome.FAIL, "request_id_missing"
            if not method.params_schema_file and not any(
                "null" in _types(b) for b in schemas.branches(props["params"])
            ):
                return ContractCheckOutcome.FAIL, "params_required"
        else:
            expected = {"method", "params"}
            if method.kind == "server_request":
                expected.add("id")
                if "id" not in props or any(
                    _types(b) - {"integer", "string"} for b in schemas.branches(props["id"])
                ):
                    return ContractCheckOutcome.FAIL, "request_id_missing"
            if not expected.issubset(required):
                return ContractCheckOutcome.FAIL, "envelope_missing"
        # 生成目录同时含独立文件和 envelope 内嵌定义，二者均须兼容。
        if method.params_schema_file:
            for params in (schemas.docs[method.params_schema_file], props["params"]):
                for rules in _variants(method) if sending_request else [method.response_rules]:
                    problem = schemas.check(params, rules, sending=sending_request)
                    if problem:
                        prefix = "request_missing:" if sending_request else "response_missing:"
                        return ContractCheckOutcome.FAIL, prefix + problem
        if method.response_schema_file:
            result = schemas.docs[method.response_schema_file]
            for rules in [method.response_rules] if sending_request else _variants(method):
                problem = schemas.check(result, rules, sending=not sending_request)
                if problem:
                    prefix = "response_missing:" if sending_request else "request_missing:"
                    return ContractCheckOutcome.FAIL, prefix + problem
        return ContractCheckOutcome.PASS, ""
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError, IndexError):
        return ContractCheckOutcome.UNCERTAIN, "schema_uncertain"


class AppServerContractEvaluator:
    def __init__(self, contract: UsedProtocolContract | None = None) -> None:
        self.contract = contract or AppServerManifestRegistry().used_contract
        self.self_check()

    def self_check(self) -> None:
        if (
            self.contract.digest() != self.contract.contract_digest
            or self.contract.evaluator_version != EVALUATOR_VERSION
        ):
            raise ValueError("契约摘要或求值器版本无效。")

    def evaluate_schema_dir(
        self, schema_root: Path, observed_version: str | None
    ) -> AppServerContractEvaluation:
        root = (
            schema_root / "json-schema" if (schema_root / "json-schema").is_dir() else schema_root
        )
        try:
            schemas = _Schemas(root)
        except SchemaBoundsExceeded:
            return self.unavailable(observed_version, "schema.bounds_exceeded")
        failures: set[str] = set()
        reasons: list[str] = []
        for method in self.contract.methods:
            outcome, reason = _check_method(schemas, method)
            if outcome != ContractCheckOutcome.PASS:
                failures.add(method.capability_id)
                label = method.method.replace("/", "_")
                reasons.append(f"{method.capability_group}.{label}.{reason}"[:128])
        if reasons:
            logging.getLogger(__name__).warning("App Server 契约受限 %s", reasons[:8])
        return self.structural_result(observed_version, frozenset(failures), tuple(reasons))

    def structural_result(
        self,
        version: str | None,
        failures: frozenset[str] = frozenset(),
        reasons: tuple[str, ...] = (),
    ) -> AppServerContractEvaluation:
        verified = frozenset(m.capability_id for m in self.contract.methods) - failures
        return CodexCompatibilityPolicy.from_capabilities(self.contract, verified, version, reasons)

    def unavailable(self, version: str | None, reason: str) -> AppServerContractEvaluation:
        return CodexCompatibilityPolicy.from_capabilities(
            self.contract, frozenset(), version, (reason,)
        )

    def apply_version_policy(
        self,
        evaluation: AppServerContractEvaluation,
        *,
        minimum_codex_version: str,
        blocked_codex_versions: frozenset[str],
    ) -> AppServerContractEvaluation:
        decision = CodexCompatibilityPolicy.resolve_allowed_commands(
            evaluation,
            accepted_digests=self.contract.accepted_digests,
            minimum_codex_version=minimum_codex_version,
            blocked_codex_versions=blocked_codex_versions,
            user_scopes=frozenset(),
            execution_lease_active=True,
        )
        if decision.state == CodexCompatibilityState.SAVED_DATA_ONLY:
            return replace(
                evaluation,
                state=decision.state,
                allowed_commands=frozenset(),
                bounded_content_enabled=False,
                degradation_reasons=decision.reasons,
            )
        return evaluation

    def apply_runtime_handshake(
        self,
        evaluation: AppServerContractEvaluation,
        *,
        initialize_ok: bool,
        failure_code: str | None,
    ) -> AppServerContractEvaluation:
        return (
            evaluation
            if initialize_ok
            else self.unavailable(
                evaluation.observed_codex_version, failure_code or "initialize.failed"
            )
        )
