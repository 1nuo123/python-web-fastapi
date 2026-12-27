"""管理员 Scope 应用服务模块。"""

from __future__ import annotations

from src.application.admin.identity.shared.admin_identity_command import (
    AdminAuditContext,
    AdminScopeCreateCommand,
    AdminScopeDeleteCommand,
    AdminScopeUpdateCommand,
)
from src.application.ports.admin_identity_port import (
    AdminIdentityDeleteResult,
    AdminIdentityPort,
    AdminScopeListQuery,
    AdminScopeSnapshot,
)


class AdminScopeService:
    """管理员 Scope 读写应用服务。"""

    def __init__(self, *, admin_identity_port: AdminIdentityPort) -> None:
        self._admin_identity_port = admin_identity_port

    def list_scopes(self, query: AdminScopeListQuery) -> list[AdminScopeSnapshot]:
        """查询管理员 scope 列表。"""

        return self._admin_identity_port.list_admin_scopes(query)

    def get_scope(self, scope_code: str) -> AdminScopeSnapshot:
        """读取管理员 scope 详情。"""

        return self._admin_identity_port.get_admin_scope(scope_code)

    def create_scope(
        self,
        command: AdminScopeCreateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminScopeSnapshot:
        """创建管理员 scope。"""

        return self._admin_identity_port.create_admin_scope(
            command,
            audit_context=audit_context,
        )

    def update_scope(
        self,
        command: AdminScopeUpdateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminScopeSnapshot:
        """更新管理员 scope。"""

        return self._admin_identity_port.update_admin_scope(
            command,
            audit_context=audit_context,
        )

    def delete_scope(
        self,
        command: AdminScopeDeleteCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminIdentityDeleteResult:
        """删除管理员 scope。"""

        return self._admin_identity_port.delete_admin_scope(
            command,
            audit_context=audit_context,
        )
