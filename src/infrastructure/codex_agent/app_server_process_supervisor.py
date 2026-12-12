"""Windows Agent 的 Codex App Server 子进程监督器。"""

from __future__ import annotations

import asyncio
import gc
import hashlib
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, cast
from uuid import uuid4

from pydantic import JsonValue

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
    AppServerSchemaManifestEnvelope,
)
from src.infrastructure.codex_agent.app_server_jsonrpc_client import (
    AppServerJsonRpcClient,
    AppServerNotificationHandler,
    AppServerRequestHandler,
    AppServerWarningHandler,
    BoundedAppServerLineReader,
)
from src.infrastructure.codex_agent.app_server_manifest_registry import AppServerManifestRegistry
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
        if resolved is None and os.name == "nt" and codex_binary.casefold() in {"codex", "codex.exe"}:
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
    def _npm_native(package: Path) -> Path | None:
        # npm may install the platform dependency inside the CLI or hoist it.
        arch = os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE", "")
        arm = arch.casefold() == "arm64"
        alias = "codex-win32-arm64" if arm else "codex-win32-x64"
        target = "aarch64-pc-windows-msvc" if arm else "x86_64-pc-windows-msvc"
        for base in (package / "node_modules" / "@openai" / alias, package.parent / alias, package):
            native = base / "vendor" / target / "bin" / "codex.exe"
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
        for part in command:
            path = Path(part).resolve()
            info = path.stat()
            entries.append((str(path), info.st_mtime_ns, info.st_size))
        return tuple(entries)

    def _matches_release_binary(self, expected_hash: str | None) -> bool:
        if not expected_hash or len(self._codex_command) != 1:
            return False
        with Path(self._codex_command[0]).open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == expected_hash

    async def _verify_schema(self, profile: AppServerSchemaManifestEnvelope) -> None:
        # The exact generator binary is already bound to the verified schema.
        if await asyncio.to_thread(self._matches_release_binary, profile.detail.generator_binary_sha256):
            return
        with tempfile.TemporaryDirectory(prefix="codex-schema-") as directory:
            generated = await self._subprocess_launcher.run_async(
                WindowsSubprocessRequest(
                    argv=(*self._codex_command, "app-server", "generate-json-schema", "--out", directory),
                    environment=CodexProcessSupport.build_standalone_environment(),
                    timeout_seconds=30,
                    log_category=WindowsSubprocessLogCategory.CODEX,
                )
            )
            if generated.return_code != 0 or not await asyncio.to_thread(
                self._manifest_registry.matches_runtime_schema,
                profile.header.codex_version,
                Path(directory),
            ):
                raise AppServerIncompatibleError("本机 Codex 协议与发行档案不一致。")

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
        self._codex_command = CodexProcessSupport.resolve_command(self._codex_binary)
        self._entry_signature = self._read_entry_signature(self._codex_command)
        codex_version = await self._read_codex_version()
        self.observed_version = codex_version
        profile = await asyncio.to_thread(self._manifest_registry.select, codex_version)
        if profile is None:
            raise AppServerIncompatibleError(
                f"当前 Codex CLI {codex_version}，需要 {self._manifest_registry.release_version}。"
            )
        await self._verify_schema(profile)
        schema_digest = profile.detail.json_schema_bundle_sha256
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
        try:
            self._process_job = WindowsProcessJob(process.pid, resume=True)
        except BaseException:
            process.kill()
            await asyncio.wait_for(process.wait(), timeout=3.0)
            raise
        if process.stdin is None or process.stdout is None or process.stderr is None:
            process.kill()
            await asyncio.wait_for(process.wait(), timeout=3.0)
            raise RuntimeError("App Server stdio管道创建失败。")
        client = AppServerJsonRpcClient(
            reader=BoundedAppServerLineReader(
                process.stdout,
                max_line_bytes=self._max_line_bytes,
            ),
            writer=process.stdin,
            max_line_bytes=self._max_line_bytes,
            notification_handler=self._notification_handler,
            request_handler=self._request_handler,
            warning_handler=self._warning_handler,
            method_catalog=profile.detail.method_catalog,
        )
        instance_id = str(uuid4())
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
        try:
            await client.start()
            initialize_result = await client.initialize(
                allow_experimental_api=profile.detail.allow_experimental_api
            )
            if self.entry_changed():
                raise RuntimeError("CLI入口在校验与初始化之间变化，将重新解析。")
        except BaseException:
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
        return tokens[-1]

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

    async def _stop_stderr_task(self) -> None:
        task = self._stderr_task
        self._stderr_task = None
        if task is not None:
            if not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
                except TimeoutError:
                    task.cancel()
            await asyncio.gather(task, return_exceptions=True)
