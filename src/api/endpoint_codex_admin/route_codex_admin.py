"""Codex 主机元数据与 Agent 发布信息路由。"""

from __future__ import annotations

import asyncio
from typing import TypeVar

from fastapi import APIRouter, Depends, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from src.api.dependency_context_accessor import DependencyContextAccessor
from src.api.web_bundle_catalog import WebBundleProvider
from src.application.codex.list_hosts_usecase import ListAllCodexHostsUsecase
from src.core.codex_contract.agent_release_manifest_contract import (
    CodexAgentReleaseDownloadEnvelope,
)
from src.core.codex_contract.host_contract import CodexHostCollection
from src.core.exception_contract.error_code_catalog_contract import SuccessCode
from src.core.http_contract.response_envelope_contract import ResponseEnvelope
from src.core.http_contract.web_bundle_contract import ApplicationModuleName, WebBundle
from src.domain.codex.codex_admin_authorization_policy import (
    CODEX_ADMIN_MANAGE_AUTHORIZATION_REQUIREMENT,
)

CODEX_ADMIN_ROUTE_TAG = "codex_admin"
CODEX_ADMIN_BEARER_SCHEME = HTTPBearer(auto_error=False)
CodexAdminResponsePayloadT = TypeVar("CodexAdminResponsePayloadT", bound=BaseModel)


class CodexAdminRouteCatalog:
    """注册独立 Codex 管理控制面。"""

    def __init__(self) -> None:
        self._accessor = DependencyContextAccessor()
        self.router = APIRouter(tags=[CODEX_ADMIN_ROUTE_TAG])
        self.router.add_api_route(
            "/admin/codex/hosts",
            self.list_hosts,
            methods=["GET"],
            response_model=ResponseEnvelope[CodexHostCollection],
            dependencies=[Depends(self.require_codex_admin_manage)],
        )
        self.router.add_api_route(
            "/codex/agent-release/current",
            self.read_current_agent_release,
            methods=["GET"],
            response_model=ResponseEnvelope[CodexAgentReleaseDownloadEnvelope],
        )

    async def require_codex_admin_manage(
        self,
        request: Request,
        _credentials: HTTPAuthorizationCredentials | None = Security(CODEX_ADMIN_BEARER_SCHEME),
    ) -> None:
        self._accessor.read_authorized_principal(
            request,
            CODEX_ADMIN_MANAGE_AUTHORIZATION_REQUIREMENT,
        )

    async def list_hosts(self, request: Request) -> ResponseEnvelope[CodexHostCollection]:
        payload = await asyncio.to_thread(self._read_host_usecase(request).execute)
        return self._response(request, payload, "Codex主机元数据读取成功。")

    async def read_current_agent_release(
        self,
        request: Request,
        _credentials: HTTPAuthorizationCredentials | None = Security(CODEX_ADMIN_BEARER_SCHEME),
    ) -> ResponseEnvelope[CodexAgentReleaseDownloadEnvelope]:
        """返回登录用户可用的 Agent 安装包及其发布清单入口。"""

        self._accessor.read_authenticated_principal(request)
        runtime = request.app.state.container.resource_mount.get_codex_control_runtime()
        service = runtime.release_catalog
        detail = await service.get_current(service.channel)
        return self._response(
            request,
            CodexAgentReleaseDownloadEnvelope(detail=detail),
            "暂无已验证发布" if detail is None else "Codex Agent 当前版本读取成功。",
        )

    def _read_host_usecase(self, request: Request) -> ListAllCodexHostsUsecase:
        runtime = request.app.state.container.resource_mount.get_codex_control_runtime()
        return ListAllCodexHostsUsecase(control_port=runtime.control_port)

    def _response(
        self,
        request: Request,
        payload: CodexAdminResponsePayloadT,
        message: str,
    ) -> ResponseEnvelope[CodexAdminResponsePayloadT]:
        return self._accessor.read_response_factory(request).build(
            code=str(SuccessCode.OK),
            message=message,
            request_scope=self._accessor.read_request_scope(request),
            data=payload,
        )


class CodexAdminBundleProvider(WebBundleProvider):
    """Codex 管理控制面模块提供者。"""

    module_name = ApplicationModuleName.CODEX_ADMIN.value

    def provide(self) -> WebBundle:
        return WebBundle(
            module_name=self.module_name,
            router=CodexAdminRouteCatalog().router,
        )
