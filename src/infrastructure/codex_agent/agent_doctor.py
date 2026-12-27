"""Agent 本地与控制面连接诊断。"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import sqlite3
import time
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

import httpx

from src.application.ports.agent_device_key_store_port import AgentDeviceKeyStorePort
from src.core.codex_contract.agent_runtime_health_contract import (
    AgentDoctorCheck,
    AgentDoctorCheckState,
    AgentDoctorExitCode,
    AgentDoctorReport,
)
from src.core.codex_contract.app_server_jsonrpc_contract import AppServerRpcError
from src.core.codex_contract.app_server_used_contract import CodexCompatibilityState
from src.core.codex_contract.connection_session_contract import CodexConnectionProtocolVersion
from src.core.http_contract.outbound_http_client_contract import AsyncHttpClientDetail
from src.infrastructure.codex_agent.agent_configuration import (
    CodexHostAgentSettings,
)
from src.infrastructure.codex_agent.agent_connection_policy import AgentControlConnectionPolicy
from src.infrastructure.codex_agent.agent_network_policy import AgentNetworkPolicy
from src.infrastructure.codex_agent.agent_runtime_status_store import AgentRuntimeStatusStore
from src.infrastructure.codex_agent.agent_secret_store import (
    AgentSecretNotFoundError,
    AgentSecretStorePort,
)
from src.infrastructure.codex_agent.app_server_contract_evaluator import AppServerContractEvaluator
from src.infrastructure.codex_agent.app_server_manifest_registry import AppServerManifestRegistry
from src.infrastructure.codex_agent.app_server_model_catalog import read_model_catalog
from src.infrastructure.codex_agent.app_server_process_supervisor import (
    LOCAL_STDERR_LINE_MAX_CHARS,
    AppServerIncompatibleError,
    AppServerProcessSupervisor,
    sanitize_local_stderr_text,
)
from src.infrastructure.logging.sensitive_text_redactor import SensitiveTextRedactor
from src.infrastructure.process.windows_subprocess_launcher import (
    WindowsSubprocessLauncher,
)
from src.infrastructure.resource_slot.shared_async_http_client import SharedAsyncHttpClient

LOCAL_STDERR_LOG_FILE_NAME: Final[str] = "app-server-stderr.log"
DOCTOR_STDERR_TAIL_LINE_LIMIT: Final[int] = 10
DOCTOR_STDERR_TAIL_READ_BYTES: Final[int] = 16_384
DOCTOR_CHECK_DETAIL_MAX_CHARS: Final[int] = 256


class AgentDoctor:
    """以只读探测为主、默认不输出敏感值的诊断器。"""

    def __init__(
        self,
        *,
        settings: CodexHostAgentSettings,
        secret_store: AgentSecretStorePort | None = None,
        device_key_store: AgentDeviceKeyStorePort | None = None,
        subprocess_launcher: WindowsSubprocessLauncher | None = None,
        local_stderr_log_path: Path | None = None,
    ) -> None:
        self._settings = settings
        self._secret_store = secret_store
        self._device_key_store = device_key_store
        self._subprocess_launcher = subprocess_launcher or WindowsSubprocessLauncher()
        self._local_stderr_log_path = local_stderr_log_path or (
            settings.agent.state_database.parent / "logs" / LOCAL_STDERR_LOG_FILE_NAME
        )
        self._stderr_redactor = SensitiveTextRedactor()
        self._registry = AppServerManifestRegistry()

    def read_recent_stderr_lines(
        self,
        *,
        max_lines: int = DOCTOR_STDERR_TAIL_LINE_LIMIT,
    ) -> tuple[str, ...]:
        """从本机受控 app-server-stderr.log 尾部只读提取最近脱敏行（严禁远端上报）。"""

        if max_lines <= 0 or not self._local_stderr_log_path.is_file():
            return ()
        try:
            with self._local_stderr_log_path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                total_size = stream.tell()
                offset = max(0, total_size - DOCTOR_STDERR_TAIL_READ_BYTES)
                stream.seek(offset, os.SEEK_SET)
                tail_bytes = stream.read()
        except OSError:
            return ()
        text = tail_bytes.decode("utf-8", errors="replace")
        raw_lines = text.splitlines()
        if offset > 0 and len(raw_lines) > 1:
            raw_lines = raw_lines[1:]
        extracted: list[str] = []
        for raw_line in raw_lines:
            cleaned = sanitize_local_stderr_text(
                raw_line,
                redactor=self._stderr_redactor,
                max_chars=LOCAL_STDERR_LINE_MAX_CHARS,
            )
            if cleaned:
                extracted.append(cleaned)
        return tuple(extracted[-max_lines:])

    def _attach_local_stderr_summary(self, check: AgentDoctorCheck) -> AgentDoctorCheck:
        if check.state not in {AgentDoctorCheckState.BLOCKED, AgentDoctorCheckState.FAILED}:
            return check
        recent_lines = self.read_recent_stderr_lines(max_lines=DOCTOR_STDERR_TAIL_LINE_LIMIT)
        if not recent_lines:
            return check
        compact_lines: list[str] = []
        for line in recent_lines:
            marker_end = line.find("] ")
            body = line[marker_end + 2 :].strip() if marker_end != -1 else line
            if body:
                compact_lines.append(body)
        if not compact_lines:
            return check
        base_detail = (check.detail or check.reason_code).rstrip("。； ")
        stderr_excerpt = " | ".join(compact_lines)
        merged_detail = (
            f"{base_detail}；本机stderr最近{len(compact_lines)}行脱敏摘要：{stderr_excerpt}"
        )[:DOCTOR_CHECK_DETAIL_MAX_CHARS]
        return check.model_copy(update={"detail": merged_detail})

    def update_health_gate(self) -> AgentDoctorReport:
        """只检查候选运行所需的本地资源，外部 CLI 和工作区仅供参考。"""
        AppServerContractEvaluator().self_check()
        database = self._check_state_database(read_only=True)
        key = self._check_secret_store()
        binary = shutil.which(self._settings.agent.codex_binary)
        checks = (
            database,
            key,
            AgentDoctorCheck(
                name="app_server",
                state=AgentDoctorCheckState.PASS,
                reason_code="contract_self_check_ok",
            ),
            AgentDoctorCheck(
                name="codex_binary",
                state=AgentDoctorCheckState.PASS if binary else AgentDoctorCheckState.WARN,
                reason_code="codex_binary_present" if binary else "codex_binary_unavailable",
            ),
            self._check_workspaces(),
        )
        healthy = all(item.state == AgentDoctorCheckState.PASS for item in (database, key))
        return AgentDoctorReport(
            agent_version=self._settings.protocol.agent_version,
            codex_version=None,
            schema_digest=None,
            state_database=self._settings.agent.state_database,
            checks=checks,
            exit_code=AgentDoctorExitCode.HEALTHY
            if healthy
            else AgentDoctorExitCode.USER_ACTION_REQUIRED,
        )

    async def run(self, *, local_only: bool = False) -> AgentDoctorReport:
        """执行本地版本、SQLite、目录、DPAPI 与控制面 DNS 检查。"""

        async def ignore(*_args: object) -> None:
            return None

        supervisor = AppServerProcessSupervisor(
            codex_binary=self._settings.agent.codex_binary,
            max_line_bytes=self._settings.agent.max_app_server_line_bytes,
            notification_handler=ignore,
            request_handler=ignore,
            warning_handler=ignore,
            logger=logging.getLogger(__name__),
            manifest_registry=self._registry,
            minimum_codex_version=self._settings.protocol.minimum_codex_version,
            blocked_codex_versions=frozenset(self._settings.protocol.blocked_codex_versions),
            allow_experimental_api=self._settings.protocol.allow_experimental_api,
            state_dir=self._settings.agent.state_database.parent,
            subprocess_launcher=self._subprocess_launcher,
            local_stderr_log_path=self._local_stderr_log_path,
        )
        self._observed_schema_digest: str | None = None
        protocol = self._attach_local_stderr_summary(
            await self._check_local_protocol(supervisor, health_only=local_only)
        )
        checks = [
            self._check_state_database(read_only=local_only),
            self._check_workspaces(),
            self._check_codex_binary(supervisor.observed_version),
            self._check_secret_store(),
            protocol,
            self._check_runtime(),
            AgentDoctorCheck(
                name="device_authentication",
                state=AgentDoctorCheckState.WARN,
                reason_code="device_identity_not_probed",
                detail="只读诊断未签发票据、未替换WSS连接；完整鉴权和升级由正常run入口执行。",
            ),
        ]
        if not local_only:
            checks.extend(
                [await self._check_control_plane_dns(), await self._check_control_plane_service()]
            )
        if local_only and supervisor.observed_version is None:
            checks = [
                item.model_copy(update={"state": AgentDoctorCheckState.WARN})
                if item.name in {"codex_binary", "app_server"}
                else item
                for item in checks
            ]
            relevant = tuple(
                item for item in checks if item.name not in {"codex_binary", "app_server"}
            )
        else:
            relevant = tuple(checks)
        exit_code = self._choose_exit_code(relevant)
        return AgentDoctorReport(
            agent_version=self._settings.protocol.agent_version,
            codex_version=supervisor.observed_version,
            schema_digest=self._observed_schema_digest,
            state_database=self._settings.agent.state_database,
            checks=tuple(checks),
            exit_code=exit_code,
        )

    async def _check_local_protocol(
        self, supervisor: AppServerProcessSupervisor, *, health_only: bool = False
    ) -> AgentDoctorCheck:
        try:
            try:
                handle = await supervisor.start()
                self._observed_schema_digest = handle.schema_digest
                evaluation = supervisor.evaluation
                if evaluation.state != CodexCompatibilityState.COMPATIBLE:
                    return AgentDoctorCheck(
                        name="app_server",
                        state=AgentDoctorCheckState.WARN,
                        reason_code=evaluation.state.value,
                        detail=", ".join(evaluation.degradation_reasons)[
                            :DOCTOR_CHECK_DETAIL_MAX_CHARS
                        ],
                    )
                if health_only:
                    return AgentDoctorCheck(
                        name="app_server",
                        state=AgentDoctorCheckState.PASS,
                        reason_code=evaluation.state.value,
                        detail="候选程序、本地配置和协议初始化可用。",
                    )
                catalog = await read_model_catalog(handle.client)
                config = await handle.client.request(
                    "config/read",
                    {"cwd": str(self._settings.workspaces[0].root), "includeLayers": False},
                    timeout_seconds=10,
                )
                if (
                    catalog.state != "ready"
                    or not isinstance(config, dict)
                    or not isinstance(config.get("config"), dict)
                ):
                    raise ValueError("本机有效配置或模型目录不可读。")
                return AgentDoctorCheck(
                    name="app_server",
                    state=AgentDoctorCheckState.PASS,
                    reason_code=evaluation.state.value,
                    detail="初始化、配置和模型目录可读；未执行模型任务。",
                )
            finally:
                await supervisor.stop()
        except AppServerIncompatibleError as exc:
            return AgentDoctorCheck(
                name="app_server",
                state=AgentDoctorCheckState.BLOCKED,
                reason_code=supervisor.evaluation.state.value,
                detail=str(exc)[:DOCTOR_CHECK_DETAIL_MAX_CHARS],
            )
        except (OSError, RuntimeError, ValueError, AppServerRpcError) as exc:
            evaluation = supervisor.evaluation
            reasons = evaluation.degradation_reasons or ("app_server_unavailable",)
            return AgentDoctorCheck(
                name="app_server",
                state=AgentDoctorCheckState.BLOCKED,
                reason_code=evaluation.state.value,
                detail=f"{', '.join(reasons)} ({type(exc).__name__})"[
                    :DOCTOR_CHECK_DETAIL_MAX_CHARS
                ],
            )

    def _check_runtime(self) -> AgentDoctorCheck:
        status = AgentRuntimeStatusStore(self._settings.agent.state_database).read()
        running = status is not None and status.connection_state not in (None, "stopped")
        return AgentDoctorCheck(
            name="agent_process",
            state=AgentDoctorCheckState.PASS if running else AgentDoctorCheckState.WARN,
            reason_code="agent_running" if running else "agent_not_running",
            detail="进程身份和投影新鲜度已核对；连接状态不等于执行能力。",
        )

    async def _check_control_plane_service(self) -> AgentDoctorCheck:
        network = AgentNetworkPolicy(self._settings.agent)
        url = self._settings.agent.control_plane_api_url
        resource = SharedAsyncHttpClient(
            AsyncHttpClientDetail(
                timeout_seconds=15, max_connections=2, max_keepalive_connections=1
            ),
            tls_context=network.tls_context,
            proxy=network.http_proxy_for(url),
            trust_env=False,
        )
        try:
            response = await resource.get_client().head(url)
            if response.status_code >= 500:
                response.raise_for_status()
            return AgentDoctorCheck(
                name="control_plane_https",
                state=(
                    AgentDoctorCheckState.WARN
                    if response.status_code in (401, 403)
                    else AgentDoctorCheckState.PASS
                ),
                reason_code="https_reachable",
                detail=f"{network.describe(url)}；HTTP {response.status_code}，仅证明HTTPS服务可达，未证明WSS鉴权。",
            )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            issue = AgentControlConnectionPolicy.issue(exc)
            return AgentDoctorCheck(
                name="control_plane_https",
                state=AgentDoctorCheckState.FAILED,
                reason_code=issue.value,
                detail=f"{network.describe(url)}；{AgentControlConnectionPolicy.describe(exc)}，根路径拒绝不代表设备凭据失效。",
            )
        finally:
            await resource.close()

    def _check_state_database(self, *, read_only: bool = False) -> AgentDoctorCheck:
        path = self._settings.agent.state_database
        try:
            if read_only:
                connection = sqlite3.connect(
                    path.resolve(strict=True).as_uri() + "?mode=ro", uri=True
                )
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                connection = sqlite3.connect(path)
            try:
                result = connection.execute("PRAGMA quick_check").fetchall()
                if not result or any(str(row[0]).casefold() != "ok" for row in result):
                    return AgentDoctorCheck(
                        name="sqlite",
                        state=AgentDoctorCheckState.BLOCKED,
                        reason_code="sqlite_integrity_failed",
                    )
            finally:
                connection.close()
            return AgentDoctorCheck(
                name="sqlite",
                state=AgentDoctorCheckState.PASS,
                reason_code="sqlite_ok",
            )
        except (sqlite3.Error, OSError):
            return AgentDoctorCheck(
                name="sqlite",
                state=AgentDoctorCheckState.FAILED,
                reason_code="sqlite_unavailable",
            )

    def _check_workspaces(self) -> AgentDoctorCheck:
        try:
            for workspace in self._settings.workspaces:
                root = workspace.root.resolve(strict=True)
                if not root.is_dir():
                    raise NotADirectoryError(str(root))
                with os.scandir(root) as entries:
                    next(entries, None)
                if workspace.allow_write and not os.access(root, os.W_OK):
                    raise PermissionError("项目目录没有所需写入权限。")
            return AgentDoctorCheck(
                name="workspace_policy",
                state=AgentDoctorCheckState.PASS,
                reason_code="workspace_policy_ok",
            )
        except OSError:
            return AgentDoctorCheck(
                name="workspace_policy",
                state=AgentDoctorCheckState.WARN,
                reason_code="workspace_root_unavailable",
            )

    def _check_codex_binary(self, version: str | None) -> AgentDoctorCheck:
        if version is None:
            return AgentDoctorCheck(
                name="codex_binary",
                state=AgentDoctorCheckState.BLOCKED,
                reason_code="codex_binary_unavailable",
            )
        return AgentDoctorCheck(
            name="codex_binary",
            state=AgentDoctorCheckState.PASS,
            reason_code="codex_binary_ok",
        )

    def _check_secret_store(self) -> AgentDoctorCheck:
        if self._settings.protocol.agent_schema_version is CodexConnectionProtocolVersion.V2:
            if self._device_key_store is None or self._settings.agent.key_id is None:
                return AgentDoctorCheck(
                    name="dpapi",
                    state=AgentDoctorCheckState.WARN,
                    reason_code="device_key_not_probed",
                )
            try:
                self._device_key_store.read_public_key(self._settings.agent.key_id)
            except (OSError, KeyError, ValueError):
                return AgentDoctorCheck(
                    name="dpapi",
                    state=AgentDoctorCheckState.BLOCKED,
                    reason_code="device_key_unavailable",
                )
            return AgentDoctorCheck(
                name="dpapi",
                state=AgentDoctorCheckState.PASS,
                reason_code="device_key_available",
            )
        if self._secret_store is None or self._settings.agent.legacy_credential_id is None:
            return AgentDoctorCheck(
                name="dpapi",
                state=AgentDoctorCheckState.WARN,
                reason_code="credential_not_probed",
            )
        try:
            self._secret_store.read(self._settings.agent.legacy_credential_id)
        except (AgentSecretNotFoundError, OSError, KeyError, ValueError):
            return AgentDoctorCheck(
                name="dpapi",
                state=AgentDoctorCheckState.BLOCKED,
                reason_code="credential_unavailable",
            )
        return AgentDoctorCheck(
            name="dpapi",
            state=AgentDoctorCheckState.PASS,
            reason_code="credential_available",
        )

    async def _check_control_plane_dns(self) -> AgentDoctorCheck:
        parsed = urlparse(self._settings.agent.control_plane_url)
        hostname = parsed.hostname
        if not hostname:
            return AgentDoctorCheck(
                name="control_plane_dns",
                state=AgentDoctorCheckState.FAILED,
                reason_code="control_plane_url_invalid",
            )
        started = time.monotonic()
        try:
            await asyncio.wait_for(
                asyncio.to_thread(socket.getaddrinfo, hostname, parsed.port or 443), timeout=10
            )
        except OSError:
            return AgentDoctorCheck(
                name="control_plane_dns",
                state=AgentDoctorCheckState.FAILED,
                reason_code="control_plane_dns_failed",
            )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return AgentDoctorCheck(
            name="control_plane_dns",
            state=AgentDoctorCheckState.PASS,
            reason_code="control_plane_dns_ok",
            detail=f"本机DNS耗时{elapsed_ms}毫秒；代理可能使用远端DNS，不代表TLS或WSS已通过。",
        )

    def _choose_exit_code(self, checks: tuple[AgentDoctorCheck, ...]) -> AgentDoctorExitCode:
        if any(
            item.state == AgentDoctorCheckState.FAILED
            and item.name in {"control_plane_dns", "control_plane_https", "device_authentication"}
            for item in checks
        ):
            return AgentDoctorExitCode.NETWORK_FAILURE
        if any(item.state == AgentDoctorCheckState.BLOCKED for item in checks):
            return AgentDoctorExitCode.COMPATIBILITY_BLOCKED
        if any(
            item.state in {AgentDoctorCheckState.WARN, AgentDoctorCheckState.FAILED}
            and item.reason_code not in {"device_identity_not_probed", "agent_not_running"}
            for item in checks
        ):
            return AgentDoctorExitCode.USER_ACTION_REQUIRED
        return AgentDoctorExitCode.HEALTHY
