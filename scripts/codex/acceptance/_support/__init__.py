"""Codex 验收脚本共用夹具：回环 TLS/认证登录、基础系统环境保留与临时状态目录。"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import ssl
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

NUXT_DEV_COMMAND: Final[tuple[str, ...]] = (
    "pnpm",
    "--dir",
    "typescript-web-nuxt",
    "exec",
    "nuxt",
    "dev",
    "--host",
    "127.0.0.1",
    "--port",
    "3000",
)


def build_acceptance_subprocess_env(
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """基于当前宿主环境构造子进程环境变量，确保 Windows 基础系统变量不丢失。"""

    env = os.environ.copy()
    if os.name == "nt":
        # Windows 的 os.environ 将键名统一为大写，复制后的普通 dict 区分大小写。
        env.update((key.upper(), value) for key, value in (overrides or {}).items())
        root = env.get("SYSTEMROOT") or env.get("WINDIR")
        drive = env.get("SYSTEMDRIVE") or (Path(root).drive if root else "") or "C:"
        env["SYSTEMDRIVE"] = drive
        env["SYSTEMROOT"] = root or f"{drive}\\Windows"
    elif overrides:
        env.update(overrides)
    return env


def allocate_free_loopback_port() -> int:
    """分配一个可用的本机回环空闲 TCP 端口。"""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


@contextmanager
def acceptance_temp_state_dir(prefix: str = "codex-acceptance-") -> Iterator[Path]:
    """创建隔离验收状态临时目录并在退出时自动清理。"""

    with tempfile.TemporaryDirectory(prefix=prefix) as directory:
        yield Path(directory)


def generate_loopback_tls_certificate(directory: Path) -> tuple[Path, Path]:
    """在指定临时目录内生成仅绑定 127.0.0.1 的短期自签名验收证书与私钥。"""

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "agent-loopback-acceptance")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=1))
        .not_valid_after(datetime.now(UTC) + timedelta(days=4))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "ca.pem"
    key_path = directory / "tls.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def build_tls_ssl_context(certificate_path: Path) -> ssl.SSLContext:
    """根据验收 CA 证书构造客户端 TLS 上下文。"""

    return ssl.create_default_context(cafile=str(certificate_path))


def websocket_endpoint(origin: str, path: str) -> str:
    """从验收 HTTP 服务的同一主机和端口构造 WebSocket 地址。"""

    parsed = urlsplit(origin)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not path.startswith("/"):
        raise ValueError("需要验收 HTTP 服务地址和绝对路由。")
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}{path}"


class AcceptanceApiClient(httpx.AsyncClient):
    """供独立验收脚本复用普通登录和成功响应的 data 读取。"""

    async def login_admin(self, password: str, *, attempts: int = 1) -> None:
        for attempt in range(attempts):
            response = await self.post(
                "/auth/token", json={"username": "admin", "password": password}
            )
            if response.status_code == 429 and attempt + 1 < attempts:
                delay = int(response.headers.get("Retry-After", "60"))
                print("LOGIN_THROTTLED", delay, flush=True)
                await asyncio.sleep(delay)
                continue
            response.raise_for_status()
            self.headers["Authorization"] = "Bearer " + response.json()["data"]["access_token"]
            return
        raise ValueError("登录尝试次数必须为正数。")

    async def request_data(self, method: str, path: str, **kwargs):
        response = await self.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()["data"]


async def async_login_browser_admin(
    client: httpx.AsyncClient,
    *,
    username: str = "admin",
    password: str = "admin",
    origin: str | None = None,
) -> str:
    """异步登录浏览器会话入口并返回 access_token，同时更新客户端默认鉴权头。"""

    headers = {"Origin": origin} if origin else None
    response = await client.post(
        "/auth/browser/token",
        json={"username": username, "password": password},
        headers=headers,
    )
    response.raise_for_status()
    token = str(response.json()["data"]["access_token"])
    client.headers["Authorization"] = f"Bearer {token}"
    if origin:
        client.headers["Origin"] = origin
    return token


async def wait_until(
    predicate: Callable[[], object],
    *,
    timeout: float = 90.0,
    task: asyncio.Task[object] | None = None,
    interval: float = 0.1,
) -> None:
    """轮询等待端到端条件成立；若受控后台任务提前异常退出则立即传播。"""

    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if task is not None and task.done():
            await task
            raise AssertionError("Agent运行循环提前结束")
        if asyncio.get_running_loop().time() >= deadline:
            for pending in asyncio.all_tasks():
                print(
                    "acceptance pending",
                    pending.get_name(),
                    [f"{frame.f_code.co_name}:{frame.f_lineno}" for frame in pending.get_stack()],
                )
            raise TimeoutError("端到端条件未在截止时间内成立")
        await asyncio.sleep(interval)
