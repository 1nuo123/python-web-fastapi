"""管理员角色应用服务模块。"""

from __future__ import annotations

from src.application.admin.identity.shared.admin_identity_command import (
    AdminAuditContext,
    AdminRoleCreateCommand,
    AdminRoleDeleteCommand,
    AdminRoleScopeReplaceCommand,
    AdminRoleUpdateCommand,
)
from src.application.ports.admin_identity_port import (
    AdminIdentityDeleteResult,
    AdminIdentityPort,
    AdminRoleListQuery,
    AdminRolePage,
    AdminRoleSnapshot,
)


class AdminRoleService:
    """管理员角色读写应用服务。"""

    def __init__(self, *, admin_identity_port: AdminIdentityPort) -> None:
        self._admin_identity_port = admin_identity_port

    def list_roles(self, query: AdminRoleListQuery) -> AdminRolePage:
        """查询管理员角色列表。"""

        return self._admin_identity_port.list_admin_roles(query)

    def get_role(self, role_key: str) -> AdminRoleSnapshot:
        """读取管理员角色详情。"""

        return self._admin_identity_port.get_admin_role(role_key)

    def create_role(
        self,
        command: AdminRoleCreateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminRoleSnapshot:
        """创建管理员角色。"""

        return self._admin_identity_port.create_admin_role(
            command,
            audit_context=audit_context,
        )

    def update_role(
        self,
        command: AdminRoleUpdateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminRoleSnapshot:
        """更新管理员角色。"""

        return self._admin_identity_port.update_admin_role(
            command,
            audit_context=audit_context,
        )

    def replace_scopes(
        self,
        command: AdminRoleScopeReplaceCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminRoleSnapshot:
        """替换管理员角色 scope。"""

        return self._admin_identity_port.replace_admin_role_scopes(
            command,
            audit_context=audit_context,
        )

    def delete_role(
        self,
        command: AdminRoleDeleteCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminIdentityDeleteResult:
        """删除管理员角色。"""

        return self._admin_identity_port.delete_admin_role(
            command,
            audit_context=audit_context,
        )
