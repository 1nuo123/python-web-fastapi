"""新增 system:manage 内置权限并幂等授予 admin 角色。"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

REVISION_ID = "202612251200"
DOWN_REVISION_ID = "202610071200"
SYSTEM_MANAGE_SCOPE_CODE = "system:manage"
SYSTEM_MANAGE_SCOPE_NAME = "system:manage"
SYSTEM_MANAGE_SCOPE_DESCRIPTION = "系统配置与热更新管理权限"
BUILTIN_SCOPE_KIND = "builtin"
ADMIN_ROLE_KEY = "admin"

revision = REVISION_ID
down_revision = DOWN_REVISION_ID
branch_labels = None
depends_on = None


def upgrade() -> None:
    """幂等写入 system:manage 到 auth_scope 并绑定给 admin 角色。"""

    connection = op.get_bind()
    connection.execute(
        sa.text(
            """
            INSERT INTO auth_scope (
                scope_code,
                scope_name,
                description,
                scope_kind,
                enabled,
                created_at,
                updated_at
            )
            VALUES (
                :scope_code,
                :scope_name,
                :description,
                :scope_kind,
                :enabled,
                CURRENT_TIMESTAMP,
                CURRENT_TIMESTAMP
            )
            ON CONFLICT (scope_code) DO NOTHING
            """
        ).bindparams(
            sa.bindparam("scope_code", SYSTEM_MANAGE_SCOPE_CODE, type_=sa.String()),
            sa.bindparam("scope_name", SYSTEM_MANAGE_SCOPE_NAME, type_=sa.String()),
            sa.bindparam("description", SYSTEM_MANAGE_SCOPE_DESCRIPTION, type_=sa.Text()),
            sa.bindparam("scope_kind", BUILTIN_SCOPE_KIND, type_=sa.String()),
            sa.bindparam("enabled", True, type_=sa.Boolean()),
        )
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO auth_role_scope (
                role_id,
                scope_code,
                created_at,
                updated_at
            )
            SELECT
                r.role_id,
                :scope_code,
                CURRENT_TIMESTAMP,
                CURRENT_TIMESTAMP
            FROM auth_role AS r
            WHERE r.role_key = :role_key
            ON CONFLICT (role_id, scope_code) DO NOTHING
            """
        ).bindparams(
            sa.bindparam("scope_code", SYSTEM_MANAGE_SCOPE_CODE, type_=sa.String()),
            sa.bindparam("role_key", ADMIN_ROLE_KEY, type_=sa.String()),
        )
    )


def downgrade() -> None:
    """解除 system:manage 绑定并移除 scope 目录项。"""

    connection = op.get_bind()
    scope_param = sa.bindparam("scope_code", SYSTEM_MANAGE_SCOPE_CODE, type_=sa.String())
    connection.execute(
        sa.text("DELETE FROM auth_role_scope WHERE scope_code = :scope_code").bindparams(
            scope_param
        )
    )
    connection.execute(
        sa.text("DELETE FROM auth_user_scope WHERE scope_code = :scope_code").bindparams(
            scope_param
        )
    )
    connection.execute(
        sa.text("DELETE FROM auth_scope WHERE scope_code = :scope_code").bindparams(scope_param)
    )
