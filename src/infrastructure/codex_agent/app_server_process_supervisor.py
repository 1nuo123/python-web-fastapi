"""Windows Agent 的 Codex App Server 子进程监督器。"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from io import TextIOWrapper
from pathlib import Path
from typing import Final, Literal, cast
from uuid import uuid4

from pydantic import JsonValue, TypeAdapter

from src.core.codex_contract.agent_diagnostic_contract import (
    AgentDiagnosticCode,
    AgentDiagnosticEnvelope,
    AgentDiagnosticHeader,
    AgentProcessExitDiagnosticDetail,
    AgentStderrDiagnosticDetail,
)
from src.core.codex_contract.app_server_jsonrpc_contract import (
    AppServerLineReaderPort,
    AppServerMessageTooLargeError,
)
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerDefaultCatalog,
    AppServerSchemaManifestEnvelope,
)
from src.core.codex_contract.app_server_used_contract import (
    AppServerContractEvaluation,
    CodexCompatibilityState,
)
from src.infrastructure.codex_agent.app_server_contract_evaluator import (
    AppServerContractEvaluator,
    SchemaBoundsExceeded,
    bounded_schema_files,
)
from src.infrastructure.codex_agent.app_server_jsonrpc_client import (
    AppServerJsonRpcClient,
    AppServerNotificationHandler,
    AppServerRequestHandler,
    AppServerWarningHandler,
    BoundedAppServerLineReader,
)
from src.infrastructure.codex_agent.app_server_manifest_registry import AppServerManifestRegistry
from src.infrastructure.codex_agent.windows_dpapi_device_key_store import (
    WindowsCurrentUserAclEnforcer,
)
from src.infrastructure.logging.sensitive_text_redactor import SensitiveTextRedactor
from src.infrastructure.process.windows_process_job import WindowsProcessJob
from src.infrastructure.process.windows_subprocess_launcher import (
    WindowsAppServerProcessExtension,
    WindowsSubprocessLauncher,
    WindowsSubprocessLogCategory,
    WindowsSubprocessRequest,
)

CODEX_PARENT_PROCESS_VARIABLES: Final = frozenset(
    {
        "CODEX_CI",
        # Codex Desktop 注入的路径可能指向另一套 alpha CLI。Agent 必须
        # 只使用自身解析出的 codex 入口，避免开发/生产串环境。
        "CODEX_CLI_PATH",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
        "CODEX_SHELL",
        "CODEX_THREAD_ID",
    }
)
UNBOUND_AGENT_DIAGNOSTIC_HOST_ID: Final = "unbound"
LOCAL_STDERR_LOG_MAX_BYTES: Final[int] = 262_144
LOCAL_STDERR_LOG_BACKUP_COUNT: Final[int] = 1
LOCAL_STDERR_LINE_MAX_CHARS: Final[int] = 512
_ANSI_ESCAPE_PATTERN: Final = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CURRENT_APP_SERVER_EVENT_INSTANCE_ID: ContextVar[str | None] = ContextVar(
    "current_app_server_event_instance_id",
    default=None,
)


def current_app_server_event_instance_id() -> str | None:
    """读取当前正在派发通知/请求/告警的 App Server 子进程代次标识。"""

    return _CURRENT_APP_SERVER_EVENT_INSTANCE_ID.get()


def sanitize_local_stderr_text(
    raw_text: str,
    *,
    redactor: SensitiveTextRedactor,
    max_chars: int = LOCAL_STDERR_LINE_MAX_CHARS,
) -> str:
    """清洗控制字符并执行敏感信息脱敏，输出单行有界可读摘要。"""

    without_ansi = _ANSI_ESCAPE_PATTERN.sub("", raw_text).replace("\t", " ")
    printable = "".join(
        ch for ch in without_ansi if ch == " " or (ch.isprintable() and ch != "\r" and ch != "\n")
    )
    collapsed = " ".join(printable.split())
    if not collapsed:
        return ""
    redacted = redactor.redact(collapsed) or ""
    bounded = redacted[:max_chars]
    encoded = bounded.encode("utf-8")
    if len(encoded) > max_chars:
        bounded = encoded[:max_chars].decode("utf-8", errors="ignore")
    return bounded


class _LocalStderrHandler(logging.handlers.RotatingFileHandler):
    """首次打开、轮换或重试时先保护本机日志，再允许写入。"""

    def __init__(self, path: Path, acl: WindowsCurrentUserAclEnforcer) -> None:
        self._acl = acl
        self._path = path
        super().__init__(
            path,
            maxBytes=LOCAL_STDERR_LOG_MAX_BYTES,
            backupCount=LOCAL_STDERR_LOG_BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )

    def _prepare_log(self) -> None:
        path = self._path
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.resolve() != path.parent.absolute():
            raise OSError("本机诊断日志目录不能经过重定向。")
        if sys.platform == "win32":
            self._acl.enforce(path.parent)
        backup = path.with_name(f"{path.name}.1")
        for candidate in (path, backup):
            if candidate.is_symlink() or (candidate.exists() and candidate.stat().st_nlink != 1):
                raise OSError("本机诊断日志不允许链接文件。")
            if candidate == path and not candidate.exists():
                candidate.touch(exist_ok=False)
            if sys.platform == "win32" and candidate.exists():
                self._acl.enforce(candidate)

    def _open(self) -> TextIOWrapper:
        self._prepare_log()
        return super()._open()

    def handleError(self, record: logging.LogRecord) -> None:
        # logging 的默认错误处理会把格式化参数复制到通用 stderr。
        self.close()


class AppServerIncompatibleError(RuntimeError):
    """CLI 已被识别，但不允许启动该版本的 App Server。"""


class CodexProcessSupport:
    """Codex 子进程入口、环境与 Windows transport 的共享支持。"""

    @staticmethod
    def build_standalone_environment() -> dict[str, str]:
        """移除父 Codex 进程注入的嵌套运行变量。"""

        environment = dict(os.environ)
        for variable_name in CODEX_PARENT_PROCESS_VARIABLES:
            environment.pop(variable_name, None)
        return environment

    @staticmethod
    def resolve_command(codex_binary: str) -> tuple[str, ...]:
        """冻结 Codex 入口，优先使用 npm 当前平台的原生文件。"""

        resolved = shutil.which(codex_binary)
        if (
            resolved is None
            and os.name == "nt"
            and codex_binary.casefold() in {"codex", "codex.exe"}
        ):
            appdata = os.environ.get("APPDATA")
            if appdata:
                native = CodexProcessSupport._npm_native(
                    Path(appdata) / "npm" / "node_modules" / "@openai" / "codex"
                )
                if native:
                    return (str(native),)
        if resolved is None:
            raise FileNotFoundError(f"找不到Codex可执行入口：{codex_binary}")
        resolved_path = Path(resolved)
        npm_entry = resolved_path.parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        if not npm_entry.is_file() and resolved_path.parent.name == ".bin":
            npm_entry = resolved_path.parent.parent / "@openai" / "codex" / "bin" / "codex.js"
        if resolved_path.resolve().name.casefold() == "codex.js":
            node_binary = shutil.which("node")
            if not node_binary:
                raise FileNotFoundError("找不到 Node.js。")
            return node_binary, str(resolved_path.resolve())
        if resolved_path.suffix.casefold() in {".cmd", ".bat", ".ps1"} and npm_entry.is_file():
            native = CodexProcessSupport._npm_native(npm_entry.parent.parent)
            if native:
                return (str(native),)
            node_binary = shutil.which("node")
            if node_binary is None:
                raise FileNotFoundError("Codex npm入口存在，但找不到Node.js。")
            return node_binary, str(npm_entry)
        return (resolved,)

    @staticmethod
    def command_files(command: tuple[str, ...]) -> tuple[Path, ...]:
        paths = {Path(part).resolve(strict=True) for part in command}
        for path in tuple(paths):
            if path.name.casefold() == "codex.js":
                native = CodexProcessSupport._npm_native(path.parent.parent)
                if native:
                    paths.add(native.resolve(strict=True))
        return tuple(sorted(paths))

    @staticmethod
    def _npm_native(package: Path) -> Path | None:
        # npm may install the platform dependency inside the CLI or hoist it.
        arch = os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get(
            "PROCESSOR_ARCHITECTURE", ""
        )
        arm = arch.casefold() == "arm64"
        alias = "codex-win32-arm64" if arm else "codex-win32-x64"
        target = "aarch64-pc-windows-msvc" if arm else "x86_64-pc-windows-msvc"
        for base in (package / "node_modules" / "@openai" / alias, package.parent / alias, package):
            for folder in ("bin", "codex"):
                native = base / "vendor" / target / folder / "codex.exe"
                if native.is_file():
                    return native
        return None

    @staticmethod
    def close_windows_subprocess_transport(process: asyncio.subprocess.Process) -> None:
        """规避 Python 3.11 Proactor 延迟析构管道的问题。"""

        if os.name != "nt":
            return
        transport = getattr(process, "_transport", None)
        if transport is not None:
            transport.close()


@dataclass(frozen=True, slots=True)
class AppServerProcessHandle:
    """一个 App Server 进程代次及其 JSON-RPC 客户端。"""

    instance_id: str
    codex_version: str
    process: asyncio.subprocess.Process
    client: AppServerJsonRpcClient
    initialize_result: JsonValue
    profile: AppServerSchemaManifestEnvelope | None = None
    schema_digest: str | None = None


class AppServerProcessSupervisor:
    """校验版本、启动 stdio App Server 并负责有序关闭。"""

    def __init__(
        self,
        *,
        codex_binary: str,
        max_line_bytes: int,
        notification_handler: AppServerNotificationHandler,
        request_handler: AppServerRequestHandler,
        warning_handler: AppServerWarningHandler,
        logger: logging.Logger,
        host_id: str = UNBOUND_AGENT_DIAGNOSTIC_HOST_ID,
        subprocess_launcher: WindowsSubprocessLauncher | None = None,
        manifest_registry: AppServerManifestRegistry | None = None,
        local_stderr_log_path: Path | None = None,
        acl_enforcer: WindowsCurrentUserAclEnforcer | None = None,
        stderr_redactor: SensitiveTextRedactor | None = None,
        minimum_codex_version: str = "0.177.3",
        blocked_codex_versions: frozenset[str] = frozenset(),
        allow_experimental_api: bool = True,
        state_dir: Path | None = None,
        on_instance_changed: Callable[[str | None], None] | None = None,
    ) -> None:
        self._codex_binary = codex_binary
        self._codex_command: tuple[str, ...] = ()
        self._max_line_bytes = max_line_bytes
        self._notification_handler = notification_handler
        self._request_handler = request_handler
        self._warning_handler = warning_handler
        self._logger = logger
        self._host_id = host_id
        self._subprocess_launcher = subprocess_launcher or WindowsSubprocessLauncher()
        self._manifest_registry = manifest_registry or AppServerManifestRegistry()
        self._evaluator = AppServerContractEvaluator(self._manifest_registry.used_contract)
        self._local_minimum = minimum_codex_version
        self._local_blocked = blocked_codex_versions
        self._minimum = minimum_codex_version
        self._trusted = True
        self.policy_recovered = False
        self._blocked = blocked_codex_versions
        self._experimental = allow_experimental_api
        self._cache = state_dir / "protocol_compat_cache.json" if state_dir else None
        self.evaluation = self._evaluator.unavailable(None, "cli.missing")
        self._local_stderr_log_path = local_stderr_log_path
        self._acl_enforcer = acl_enforcer or WindowsCurrentUserAclEnforcer(
            self._subprocess_launcher
        )
        self._stderr_redactor = stderr_redactor or SensitiveTextRedactor()
        self._on_instance_changed = on_instance_changed
        self._local_stderr_logger: logging.Logger | None = None
        self._local_stderr_handler: logging.handlers.RotatingFileHandler | None = None
        self._handle: AppServerProcessHandle | None = None
        self.observed_version: str | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._process_job: WindowsProcessJob | None = None
        self._stop_lock = asyncio.Lock()
        self._entry_signature: tuple[tuple[str, int, int], ...] = ()

    def entry_changed(self) -> bool:
        return self._entry_signature != self._read_entry_signature(
            CodexProcessSupport.resolve_command(self._codex_binary)
        )

    @staticmethod
    def _read_entry_signature(command: tuple[str, ...]) -> tuple[tuple[str, int, int], ...]:
        entries = []
        for path in CodexProcessSupport.command_files(command):
            info = path.stat()
            entries.append((str(path), info.st_mtime_ns, info.st_size))
        return tuple(entries)

    def _cache_key(self, version: str) -> tuple[str, str | None]:
        files = []
        for name, mtime, size in self._entry_signature:
            with Path(name).open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
                files.append((name, mtime, size, digest))
        contract = self._evaluator.contract
        source = json.dumps(
            [
                files,
                version,
                contract.contract_digest,
                contract.evaluator_version,
                self._experimental,
            ]
        )
        return hashlib.sha256(source.encode()).hexdigest(), files[0][3] if len(files) == 1 else None

    def _cached(
        self, key: str, value: AppServerContractEvaluation | None = None
    ) -> AppServerContractEvaluation | None:
        path = self._cache
        if not path:
            return None
        adapter = TypeAdapter(AppServerContractEvaluation)
        entries: dict[str, object] = {}
        try:
            if path.stat().st_size <= 1 << 20:
                raw = json.loads(path.read_bytes())
                if isinstance(raw, dict):
                    entries = raw
            if value is None and key in entries:
                cached = adapter.validate_python(entries[key])
                contract = self._evaluator.contract
                if (
                    cached.used_contract_digest != contract.contract_digest
                    or cached.evaluator_version != contract.evaluator_version
                    or cached.observed_codex_version != self.observed_version
                    or cached.legacy_schema_digest is not None
                    and not re.fullmatch(r"[0-9a-f]{64}", cached.legacy_schema_digest)
                ):
                    return None
                # 只复用结构证据，权限按本机当前目录和版本策略计算。
                missing = (
                    frozenset(m.capability_id for m in contract.methods)
                    - cached.verified_capabilities
                )
                value = replace(
                    self._evaluator.structural_result(
                        self.observed_version, missing, cached.degradation_reasons
                    ),
                    legacy_schema_digest=cached.legacy_schema_digest,
                )
        except (ValueError, OSError, RecursionError):
            entries = {}
        if value is not None:
            entries.pop(key, None)
            entries[key] = adapter.dump_python(value, mode="json")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
                try:
                    with tmp:
                        tmp.write(json.dumps(dict(list(entries.items())[-8:])).encode())
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            except OSError:
                self._logger.warning("协议缓存暂不可写。")
        return value

    async def _generate_schema(self, root: Path) -> None:
        process = await self._subprocess_launcher.create_async(
            WindowsSubprocessRequest(
                argv=(
                    *self._codex_command,
                    "app-server",
                    "generate-json-schema",
                    "--out",
                    str(root),
                ),
                environment=CodexProcessSupport.build_standalone_environment(),
                log_category=WindowsSubprocessLogCategory.CODEX,
                extension=WindowsAppServerProcessExtension(start_suspended=True),
            ),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        job = None
        try:
            job = WindowsProcessJob(process.pid, resume=True)
            async with asyncio.timeout(30):
                while process.returncode is None:
                    await asyncio.sleep(0.1)
                    await asyncio.to_thread(bounded_schema_files, root)
                if process.returncode != 0:
                    raise RuntimeError("schema.generation_failed")
        finally:
            if job:
                try:
                    job.terminate()
                finally:
                    job.close()
            elif process.returncode is None:
                process.kill()
            await process.wait()
            CodexProcessSupport.close_windows_subprocess_transport(process)

    async def _evaluate_structure(self, version: str) -> AppServerContractEvaluation:
        key, digest = await asyncio.to_thread(self._cache_key, version)
        profile = self._manifest_registry.select(version)
        if profile and digest and digest == profile.detail.generator_binary_sha256:
            return replace(
                self._evaluator.structural_result(version),
                legacy_schema_digest=profile.detail.json_schema_bundle_sha256,
            )
        cached = await asyncio.to_thread(self._cached, key)
        if cached is not None:
            return cached
        with tempfile.TemporaryDirectory(prefix="codex-schema-") as tmp:
            try:
                await self._generate_schema(Path(tmp))
                result = await asyncio.to_thread(
                    self._evaluator.evaluate_schema_dir, Path(tmp), version
                )
                if profile and result.state == CodexCompatibilityState.COMPATIBLE:
                    # 旧控制面只能信任实际匹配的全量目录。结构通过本身不证明逐字节相同。
                    result = replace(
                        result,
                        legacy_schema_digest=await asyncio.to_thread(
                            self._manifest_registry.calculate_directory_digest, tmp
                        ),
                    )
            except SchemaBoundsExceeded:
                result = self._evaluator.unavailable(version, "schema.bounds_exceeded")
        if self.entry_changed():
            raise RuntimeError("cli.changed")
        await asyncio.to_thread(self._cached, key, result)
        return result

    def apply_server_policy(self, minimum: str, blocked: frozenset[str], trusted: bool) -> bool:
        from src.core.codex_contract.agent_release_manifest_contract import (
            parse_agent_release_version,
        )

        self._minimum = max(self._local_minimum, minimum, key=parse_agent_release_version)
        self._blocked = self._local_blocked | blocked
        self._trusted = trusted
        self.policy_recovered = False
        if (
            self.evaluation.degradation_reasons
            and self.evaluation.degradation_reasons[0]
            in {"contract.digest_untrusted", "version.below_minimum", "version.blocked"}
            and trusted
            and self.observed_version
        ):
            candidate = self._evaluator.apply_version_policy(
                self._evaluator.structural_result(self.observed_version),
                minimum_codex_version=self._minimum,
                blocked_codex_versions=self._blocked,
            )
            self.policy_recovered = candidate.state != CodexCompatibilityState.SAVED_DATA_ONLY
        result = self._evaluator.apply_version_policy(
            self.evaluation,
            minimum_codex_version=self._minimum,
            blocked_codex_versions=self._blocked,
        )
        if not trusted:
            result = self._evaluator.unavailable(self.observed_version, "contract.digest_untrusted")
        changed = result.state != self.evaluation.state
        self.evaluation = result
        return changed

    def _method_allowed(self, method: str) -> bool:
        for item in self._evaluator.contract.methods:
            if (
                item.method == method
                and item.capability_id in self.evaluation.verified_capabilities
            ):
                if self.evaluation.state == CodexCompatibilityState.ONLINE_READ_VERIFIED:
                    return item.capability_id in {"core_read", "bounded_content"}
                return True
        return False

    @property
    def current_handle(self) -> AppServerProcessHandle | None:
        return self._handle

    @property
    def handle(self) -> AppServerProcessHandle:
        """读取已启动进程句柄。"""

        if self._handle is None:
            raise RuntimeError("App Server尚未启动。")
        return self._handle

    async def start(self) -> AppServerProcessHandle:
        """启动新进程代次并完成 initialize/initialized。"""

        if self._handle is not None:
            raise RuntimeError("App Server监督器不能重复启动。")
        self.observed_version = None
        self.evaluation = self._evaluator.unavailable(None, "cli.missing")
        try:
            self._codex_command = CodexProcessSupport.resolve_command(self._codex_binary)
            self._entry_signature = self._read_entry_signature(self._codex_command)
            codex_version = await self._read_codex_version()
            self.observed_version = codex_version
            structure = await self._evaluate_structure(codex_version)
        except (OSError, ValueError, RuntimeError) as exc:
            reason = (
                "cli.missing"
                if isinstance(exc, FileNotFoundError) and self.observed_version is None
                else "schema.generation_failed"
            )
            self.evaluation = self._evaluator.unavailable(self.observed_version, reason)
            raise AppServerIncompatibleError(reason) from exc
        self.evaluation = self._evaluator.apply_version_policy(
            structure,
            minimum_codex_version=self._minimum,
            blocked_codex_versions=self._blocked,
        )
        if not self._trusted:
            self.evaluation = self._evaluator.unavailable(
                codex_version, "contract.digest_untrusted"
            )
        if not self._experimental:
            self.evaluation = self._evaluator.unavailable(
                codex_version, "history.experimental_required"
            )
        if self.evaluation.state == CodexCompatibilityState.SAVED_DATA_ONLY:
            raise AppServerIncompatibleError(", ".join(self.evaluation.degradation_reasons))
        profile = self._manifest_registry.recommended_manifest()
        schema_digest = self.evaluation.legacy_schema_digest or self.evaluation.used_contract_digest
        try:
            process = await self._subprocess_launcher.create_async(
                WindowsSubprocessRequest(
                    argv=(*self._codex_command, "app-server", "--stdio"),
                    environment=CodexProcessSupport.build_standalone_environment(),
                    stream_limit_bytes=self._max_line_bytes + 1,
                    log_category=WindowsSubprocessLogCategory.CODEX,
                    extension=WindowsAppServerProcessExtension(start_suspended=True),
                ),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, RuntimeError, ValueError):
            self.evaluation = self._evaluator.unavailable(codex_version, "initialize.failed")
            raise
        try:
            self._process_job = WindowsProcessJob(process.pid, resume=True)
            if process.stdin is None or process.stdout is None or process.stderr is None:
                raise RuntimeError("App Server stdio管道创建失败。")
        except BaseException:
            if self._process_job is not None:
                self._process_job.close()
                self._process_job = None
            if process.returncode is None:
                process.kill()
            await asyncio.wait_for(process.wait(), timeout=3.0)
            CodexProcessSupport.close_windows_subprocess_transport(process)
            self.evaluation = self._evaluator.unavailable(codex_version, "initialize.failed")
            raise
        instance_id = str(uuid4())

        async def bound_notification(method: str, params: JsonValue) -> None:
            token = _CURRENT_APP_SERVER_EVENT_INSTANCE_ID.set(instance_id)
            try:
                await self._notification_handler(method, params)
            finally:
                _CURRENT_APP_SERVER_EVENT_INSTANCE_ID.reset(token)

        async def bound_request(
            request_id: int | str,
            method: str,
            params: JsonValue,
        ) -> None:
            token = _CURRENT_APP_SERVER_EVENT_INSTANCE_ID.set(instance_id)
            try:
                await self._request_handler(request_id, method, params)
            finally:
                _CURRENT_APP_SERVER_EVENT_INSTANCE_ID.reset(token)

        async def bound_warning(warning: object) -> None:
            token = _CURRENT_APP_SERVER_EVENT_INSTANCE_ID.set(instance_id)
            try:
                await cast(Callable[[object], asyncio.Future[None]], self._warning_handler)(warning)
            finally:
                _CURRENT_APP_SERVER_EVENT_INSTANCE_ID.reset(token)

        client = AppServerJsonRpcClient(
            reader=BoundedAppServerLineReader(
                process.stdout,
                max_line_bytes=self._max_line_bytes,
            ),
            writer=process.stdin,
            max_line_bytes=self._max_line_bytes,
            notification_handler=bound_notification,
            request_handler=bound_request,
            warning_handler=cast(AppServerWarningHandler, bound_warning),
            method_catalog=tuple(
                p
                for p in AppServerDefaultCatalog().build_method_catalog()
                if self._method_allowed(p.method.value)
            ),
        )
        self._stderr_task = asyncio.create_task(
            self._drain_stderr(
                BoundedAppServerLineReader(
                    process.stderr,
                    max_line_bytes=self._max_line_bytes,
                ),
                instance_id=instance_id,
                process_id=process.pid,
                codex_version=codex_version,
            )
        )
        provisional_handle = AppServerProcessHandle(
            instance_id=instance_id,
            codex_version=codex_version,
            process=process,
            client=client,
            initialize_result=None,
            profile=profile,
            schema_digest=schema_digest,
        )
        # App Server may emit notifications while initialize is in flight. Publish
        # the process identity first so callbacks can bind those events safely.
        self._handle = provisional_handle
        if self._on_instance_changed is not None:
            self._on_instance_changed(instance_id)
        try:
            await client.start()
            initialize_result = await client.initialize(allow_experimental_api=self._experimental)
            if self.entry_changed():
                raise RuntimeError("CLI入口在校验与初始化之间变化，将重新解析。")
            self.evaluation = self._evaluator.apply_runtime_handshake(
                self.evaluation, initialize_ok=True, failure_code=None
            )
        except BaseException:
            self.evaluation = self._evaluator.apply_runtime_handshake(
                self.evaluation, initialize_ok=False, failure_code="initialize.failed"
            )
            try:
                await self.stop()
            except (OSError, RuntimeError):
                self._logger.exception("App Server初始化失败后的进程收尾未完成。")
            raise
        self._handle = AppServerProcessHandle(
            instance_id=instance_id,
            codex_version=codex_version,
            process=process,
            client=client,
            initialize_result=initialize_result,
            profile=profile,
            schema_digest=schema_digest,
        )
        return self._handle

    async def stop(self, *, grace_seconds: float = 3.0) -> None:
        """停止接受 RPC 后关闭客户端，并在宽限期后终止子进程。"""

        async with self._stop_lock:
            await self._stop_process(grace_seconds)

    async def _stop_process(self, grace_seconds: float) -> None:
        handle = self._handle
        if handle is None:
            await self._stop_stderr_task()
            return
        if handle.process.stdin is not None and not handle.process.stdin.is_closing():
            handle.process.stdin.close()
            try:
                await asyncio.wait_for(handle.process.stdin.wait_closed(), timeout=grace_seconds)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass
        if handle.process.returncode is None:
            try:
                await asyncio.wait_for(handle.process.wait(), timeout=grace_seconds)
            except TimeoutError:
                if self._process_job is not None:
                    self._process_job.terminate()
                if handle.process.returncode is None:
                    try:
                        handle.process.terminate()
                    except ProcessLookupError:
                        pass  # 退出检查与系统调用之间的正常竞争；仍须确认整个Job。
                try:
                    await asyncio.wait_for(handle.process.wait(), timeout=grace_seconds)
                except TimeoutError:
                    if handle.process.returncode is None:
                        try:
                            handle.process.kill()
                        except ProcessLookupError:
                            pass  # 不等同于进程树已停止，继续等待并检查Job。
                    await asyncio.wait_for(handle.process.wait(), timeout=grace_seconds)
        if self._process_job is not None:
            self._process_job.terminate()
            deadline = asyncio.get_running_loop().time() + grace_seconds
            while self._process_job.active_processes:
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("Remote进程树尚未确认停止，禁止发送execution_stopped。")
                await asyncio.sleep(0.05)
            self._process_job.close()
            self._process_job = None
        await asyncio.sleep(0)
        await asyncio.wait_for(handle.client.close(), timeout=grace_seconds)
        self._handle = None
        if self._on_instance_changed is not None:
            self._on_instance_changed(None)
        await asyncio.wait_for(self._stop_stderr_task(), timeout=grace_seconds)
        if handle.process.returncode not in {None, 0}:
            self._logger.warning(
                AgentDiagnosticEnvelope(
                    header=AgentDiagnosticHeader(
                        detail_kind=AgentDiagnosticCode.APP_SERVER_EXIT_NON_ZERO,
                        host_id=self._host_id,
                        app_server_instance_id=handle.instance_id,
                        process_id=handle.process.pid,
                        codex_version=handle.codex_version,
                        occurred_at=datetime.now(UTC),
                    ),
                    detail=AgentProcessExitDiagnosticDetail(exit_code=handle.process.returncode),
                ).to_log_line()
            )
        CodexProcessSupport.close_windows_subprocess_transport(handle.process)
        del handle
        gc.collect()
        await asyncio.sleep(0)

    async def restart(self) -> AppServerProcessHandle:
        """显式创建新 App Server 代次；旧审批 RPC id 随旧客户端失效。"""

        await self.stop()
        return await self.start()

    async def _read_codex_version(self) -> str:
        """读取规范化的语义版本字符串。"""

        result = await self._subprocess_launcher.run_async(
            WindowsSubprocessRequest(
                argv=(*self._codex_command, "--version"),
                timeout_seconds=10,
                environment=CodexProcessSupport.build_standalone_environment(),
                log_category=WindowsSubprocessLogCategory.CODEX,
            )
        )
        if result.return_code != 0:
            raise RuntimeError("无法读取本机Codex版本。")
        tokens = result.stdout.strip().split()
        if not tokens:
            raise RuntimeError("本机Codex未返回版本。")
        version = tokens[-1]
        if len(version) > 64:
            raise ValueError("本机 Codex 版本标识超长。")
        return version

    async def _drain_stderr(
        self,
        reader: AppServerLineReaderPort,
        *,
        instance_id: str,
        process_id: int | None,
        codex_version: str,
    ) -> None:
        """独立排空有界行长 stderr，避免阻塞 App Server。"""

        line_number = 0
        while True:
            line_number += 1
            try:
                line = await reader.readline()
            except AppServerMessageTooLargeError:
                self._log_stderr_diagnostic(
                    code=AgentDiagnosticCode.APP_SERVER_STDERR_TOO_LONG,
                    instance_id=instance_id,
                    process_id=process_id,
                    codex_version=codex_version,
                    line_number=line_number,
                    byte_count=self._max_line_bytes + 1,
                    digest=None,
                )
                continue
            if not line:
                return
            bounded_line = line[: self._max_line_bytes]
            if bounded_line.strip():
                digest = hashlib.sha256(bounded_line).hexdigest()[:16]
                self._log_stderr_diagnostic(
                    code=AgentDiagnosticCode.APP_SERVER_STDERR,
                    instance_id=instance_id,
                    process_id=process_id,
                    codex_version=codex_version,
                    line_number=line_number,
                    byte_count=len(bounded_line),
                    digest=digest,
                )
                await asyncio.to_thread(
                    self._write_local_redacted_stderr_line,
                    bounded_line,
                    instance_id=instance_id,
                )

    def _log_stderr_diagnostic(
        self,
        *,
        code: AgentDiagnosticCode,
        instance_id: str,
        process_id: int | None,
        codex_version: str,
        line_number: int,
        byte_count: int,
        digest: str | None,
    ) -> None:
        """记录一条不包含标准错误原文的结构化诊断。"""

        self._logger.warning(
            AgentDiagnosticEnvelope(
                header=AgentDiagnosticHeader(
                    detail_kind=code,
                    host_id=self._host_id,
                    app_server_instance_id=instance_id,
                    process_id=process_id,
                    codex_version=codex_version,
                    occurred_at=datetime.now(UTC),
                ),
                detail=AgentStderrDiagnosticDetail(
                    kind=cast(
                        Literal[
                            "agent.app_server.stderr",
                            "agent.app_server.stderr_too_long",
                        ],
                        code.value,
                    ),
                    line_number=line_number,
                    byte_count=byte_count,
                    digest=digest,
                ),
            ).to_log_line()
        )

    def _ensure_local_stderr_logger(self) -> logging.Logger | None:
        if self._local_stderr_log_path is None:
            return None
        if self._local_stderr_logger is not None:
            return self._local_stderr_logger
        log_path = self._local_stderr_log_path
        handler = _LocalStderrHandler(log_path, self._acl_enforcer)
        handler.setFormatter(logging.Formatter("%(message)s"))
        stderr_logger = logging.Logger(f"codex_app_server_stderr.{id(self)}", level=logging.INFO)
        stderr_logger.propagate = False
        stderr_logger.addHandler(handler)
        self._local_stderr_handler = handler
        self._local_stderr_logger = stderr_logger
        return stderr_logger

    def _write_local_redacted_stderr_line(
        self,
        bounded_line: bytes,
        *,
        instance_id: str,
    ) -> None:
        if self._local_stderr_log_path is None:
            return
        decoded = bounded_line.decode("utf-8", errors="replace")
        prefix = f"{datetime.now(UTC).isoformat()} [instance={instance_id}] "
        remaining_budget = max(1, LOCAL_STDERR_LINE_MAX_CHARS - len(prefix))
        sanitized = sanitize_local_stderr_text(
            decoded,
            redactor=self._stderr_redactor,
            max_chars=remaining_budget,
        )
        if not sanitized:
            return
        formatted = f"{prefix}{sanitized}"[:LOCAL_STDERR_LINE_MAX_CHARS]
        encoded = formatted.encode("utf-8")
        if len(encoded) > LOCAL_STDERR_LINE_MAX_CHARS:
            formatted = encoded[:LOCAL_STDERR_LINE_MAX_CHARS].decode("utf-8", errors="ignore")
        try:
            stderr_logger = self._ensure_local_stderr_logger()
            if stderr_logger is not None:
                stderr_logger.info("%s", formatted)
        except OSError:
            return

    def _close_local_stderr_logger(self) -> None:
        handler = self._local_stderr_handler
        stderr_logger = self._local_stderr_logger
        self._local_stderr_handler = None
        self._local_stderr_logger = None
        if stderr_logger is not None and handler is not None:
            stderr_logger.removeHandler(handler)
        if handler is not None:
            try:
                handler.close()
            except OSError:
                pass

    async def _stop_stderr_task(self) -> None:
        task = self._stderr_task
        self._stderr_task = None
        try:
            if task is not None:
                if not task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
                    except TimeoutError:
                        task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            self._close_local_stderr_logger()
