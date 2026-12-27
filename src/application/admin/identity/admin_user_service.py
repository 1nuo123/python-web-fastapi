"""管理员用户应用服务模块。"""

from __future__ import annotations

from src.application.admin.identity.shared.admin_identity_command import (
    AdminAuditContext,
    AdminUserCreateCommand,
    AdminUserDeleteCommand,
    AdminUserPasswordResetCommand,
    AdminUserRoleReplaceCommand,
    AdminUserScopeReplaceCommand,
    AdminUserUpdateCommand,
)
from src.application.ports.admin_identity_port import (
    AdminIdentityDeleteResult,
    AdminIdentityPort,
    AdminUserListQuery,
    AdminUserPage,
    AdminUserSnapshot,
)


class AdminUserService:
    """管理员用户读写应用服务。"""

    def __init__(self, *, admin_identity_port: AdminIdentityPort) -> None:
        self._admin_identity_port = admin_identity_port

    def list_users(self, query: AdminUserListQuery) -> AdminUserPage:
        """查询管理员用户列表。"""

        return self._admin_identity_port.list_admin_users(query)

    def get_user(self, subject_id: str) -> AdminUserSnapshot:
        """读取管理员用户详情。"""

        return self._admin_identity_port.get_admin_user(subject_id)

    def create_user(
        self,
        command: AdminUserCreateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """创建管理员用户。"""

        return self._admin_identity_port.create_admin_user(
            command,
            audit_context=audit_context,
        )

    def update_user(
        self,
        command: AdminUserUpdateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """更新管理员用户。"""

        return self._admin_identity_port.update_admin_user(
            command,
            audit_context=audit_context,
        )

    def reset_password(
        self,
        command: AdminUserPasswordResetCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """重置管理员用户密码。"""

        return self._admin_identity_port.reset_admin_user_password(
            command,
            audit_context=audit_context,
        )

    def replace_roles(
        self,
        command: AdminUserRoleReplaceCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """替换管理员用户角色。"""

        return self._admin_identity_port.replace_admin_user_roles(
            command,
            audit_context=audit_context,
        )

    def replace_scopes(
        self,
        command: AdminUserScopeReplaceCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """替换管理员用户直接 scope。"""

        return self._admin_identity_port.replace_admin_user_scopes(
            command,
            audit_context=audit_context,
        )

    def delete_user(
        self,
        command: AdminUserDeleteCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminIdentityDeleteResult:
        """停用管理员用户。"""

        return self._admin_identity_port.delete_admin_user(
            command,
            audit_context=audit_context,
        )
