"""管理员身份资源。"""

from __future__ import annotations

from datetime import UTC, datetime

from src.application.admin.identity.shared.admin_identity_command import (
    AdminAuditContext,
    AdminRoleCreateCommand,
    AdminRoleDeleteCommand,
    AdminRoleScopeReplaceCommand,
    AdminRoleUpdateCommand,
    AdminScopeCreateCommand,
    AdminScopeDeleteCommand,
    AdminScopeUpdateCommand,
    AdminUserCreateCommand,
    AdminUserDeleteCommand,
    AdminUserPasswordResetCommand,
    AdminUserRoleReplaceCommand,
    AdminUserScopeReplaceCommand,
    AdminUserUpdateCommand,
    InitialAdminCreateResult,
)
from src.application.ports.admin_identity_port import (
    AdminIdentityDeleteResult,
    AdminRoleListQuery,
    AdminRolePage,
    AdminRoleSnapshot,
    AdminScopeListQuery,
    AdminScopeSnapshot,
    AdminUserListQuery,
    AdminUserPage,
    AdminUserSnapshot,
)
from src.core.logging_contract.log_event_contract import LogPersistencePriority
from src.core.persistence_contract.unit_of_work_contract import PersistenceSession
from src.core.security_contract.security_event_contract import (
    SecurityEventEnvelope,
    SecurityEventType,
)
from src.infrastructure.logging.database_log_writer import DatabaseLogWriter
from src.infrastructure.observability.prometheus_metrics_registry import (
    SecurityEventMetric,
)
from src.infrastructure.persistence.repository_impl.log_record_repository_impl import (
    LogRecordRepositoryImpl,
)
from src.infrastructure.resource_mount.shared_resource_lifecycle import SharedResourceLifecycle


class AdminIdentityResourceFacade(SharedResourceLifecycle):
    """管理员身份资源门面。"""

    def list_admin_scopes(
        self,
        query: AdminScopeListQuery,
    ) -> list[AdminScopeSnapshot]:
        """查询管理员 scope 列表。"""

        unit_of_work = self.create_unit_of_work()
        try:
            repository = self.create_admin_identity_repository(unit_of_work.get_session())
            return repository.list_scopes(query)
        finally:
            unit_of_work.dispose()

    def get_admin_scope(self, scope_code: str) -> AdminScopeSnapshot:
        """读取管理员 scope 详情。"""

        unit_of_work = self.create_unit_of_work()
        try:
            repository = self.create_admin_identity_repository(unit_of_work.get_session())
            return repository.get_scope(scope_code)
        finally:
            unit_of_work.dispose()

    def create_admin_scope(
        self,
        command: AdminScopeCreateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminScopeSnapshot:
        """创建管理员 scope 并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.create_scope(command)
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=snapshot.scope_code,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def update_admin_scope(
        self,
        command: AdminScopeUpdateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminScopeSnapshot:
        """更新管理员 scope 并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.update_scope(command)
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.scope_code,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def delete_admin_scope(
        self,
        command: AdminScopeDeleteCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminIdentityDeleteResult:
        """删除管理员 scope 并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            result = repository.delete_scope(command)
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.scope_code,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return result
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def list_admin_roles(self, query: AdminRoleListQuery) -> AdminRolePage:
        """查询管理员角色列表。"""

        unit_of_work = self.create_unit_of_work()
        try:
            repository = self.create_admin_identity_repository(unit_of_work.get_session())
            return repository.list_roles(query)
        finally:
            unit_of_work.dispose()

    def get_admin_role(self, role_key: str) -> AdminRoleSnapshot:
        """读取管理员角色详情。"""

        unit_of_work = self.create_unit_of_work()
        try:
            repository = self.create_admin_identity_repository(unit_of_work.get_session())
            return repository.get_role(role_key)
        finally:
            unit_of_work.dispose()

    def create_admin_role(
        self,
        command: AdminRoleCreateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminRoleSnapshot:
        """创建管理员角色并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.create_role(command)
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=snapshot.role_key,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def update_admin_role(
        self,
        command: AdminRoleUpdateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminRoleSnapshot:
        """更新管理员角色并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.update_role(command)
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.role_key,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def replace_admin_role_scopes(
        self,
        command: AdminRoleScopeReplaceCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminRoleSnapshot:
        """替换管理员角色 scope 并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.replace_role_scopes(command)
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.role_key,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def delete_admin_role(
        self,
        command: AdminRoleDeleteCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminIdentityDeleteResult:
        """删除管理员角色并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            result = repository.delete_role(command)
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.role_key,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return result
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def list_admin_users(self, query: AdminUserListQuery) -> AdminUserPage:
        """查询管理员用户列表。"""

        unit_of_work = self.create_unit_of_work()
        try:
            repository = self.create_admin_identity_repository(unit_of_work.get_session())
            return repository.list_users(query)
        finally:
            unit_of_work.dispose()

    def get_admin_user(self, subject_id: str) -> AdminUserSnapshot:
        """读取管理员用户详情。"""

        unit_of_work = self.create_unit_of_work()
        try:
            repository = self.create_admin_identity_repository(unit_of_work.get_session())
            return repository.get_user(subject_id)
        finally:
            unit_of_work.dispose()

    def create_admin_user(
        self,
        command: AdminUserCreateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """创建管理员用户并在同一事务写入持久审计记录。"""

        password_hash = self.get_password_hasher().hash_password(command.password_plain)
        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.create_user(
                command=command,
                password_hash=password_hash,
            )
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=snapshot.subject_id,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def update_admin_user(
        self,
        command: AdminUserUpdateCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """更新管理员用户并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.update_user(command)
            if command.is_active is False:
                self.create_refresh_token_repository(
                    session
                ).revoke_active_token_sessions_by_subject_id(
                    subject_id=command.subject_id,
                    revoked_at=datetime.now(UTC),
                )
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.subject_id,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def reset_admin_user_password(
        self,
        command: AdminUserPasswordResetCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """重置管理员用户密码并在同一事务写入持久审计记录。"""

        password_hash = self.get_password_hasher().hash_password(command.password_plain)
        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.reset_user_password(
                command=command,
                password_hash=password_hash,
            )
            self.create_refresh_token_repository(
                session
            ).revoke_active_token_sessions_by_subject_id(
                subject_id=command.subject_id,
                revoked_at=datetime.now(UTC),
            )
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.subject_id,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def replace_admin_user_roles(
        self,
        command: AdminUserRoleReplaceCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """替换管理员用户角色并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.replace_user_roles(command)
            self.create_refresh_token_repository(
                session
            ).revoke_active_token_sessions_by_subject_id(
                subject_id=command.subject_id,
                revoked_at=datetime.now(UTC),
            )
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.subject_id,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def replace_admin_user_scopes(
        self,
        command: AdminUserScopeReplaceCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminUserSnapshot:
        """替换管理员用户直接 scope 并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            snapshot = repository.replace_user_scopes(command)
            self.create_refresh_token_repository(
                session
            ).revoke_active_token_sessions_by_subject_id(
                subject_id=command.subject_id,
                revoked_at=datetime.now(UTC),
            )
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.subject_id,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return snapshot
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def delete_admin_user(
        self,
        command: AdminUserDeleteCommand,
        *,
        audit_context: AdminAuditContext | None = None,
    ) -> AdminIdentityDeleteResult:
        """停用管理员用户并在同一事务写入持久审计记录。"""

        unit_of_work = self.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self.create_admin_identity_repository(session)
            result = repository.disable_user(command)
            self.create_refresh_token_repository(
                session
            ).revoke_active_token_sessions_by_subject_id(
                subject_id=command.subject_id,
                revoked_at=datetime.now(UTC),
            )
            security_event = self._persist_identity_audit_in_session(
                session=session,
                audit_context=audit_context,
                target_id=command.subject_id,
            )
            unit_of_work.commit()
            self._emit_post_commit_audit_metric(security_event)
            return result
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def create_initial_admin_user(
        self,
        *,
        username: str,
        password_hash: str,
        subject_id: str | None,
    ) -> InitialAdminCreateResult:
        """创建首个管理员用户。"""

        unit_of_work = self.create_unit_of_work()
        try:
            repository = self.create_admin_identity_repository(unit_of_work.get_session())
            result = repository.create_initial_admin_user(
                username=username,
                password_hash=password_hash,
                subject_id=subject_id,
            )
            unit_of_work.commit()
            return result
        except Exception:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def _persist_identity_audit_in_session(
        self,
        *,
        session: PersistenceSession,
        audit_context: AdminAuditContext | None,
        target_id: str,
    ) -> SecurityEventEnvelope | None:
        """在同一数据库工作单元内构造并写入标准后台身份审计记录。"""

        if audit_context is None:
            return None
        security_event = (
            self.get_security_event_builder().build_admin_identity_changed_event_from_metadata(
                request_id=audit_context.request_id,
                trace_id=audit_context.trace_id,
                request_path=audit_context.request_path,
                request_method=audit_context.request_method,
                actor_subject_id=audit_context.actor_subject_id,
                operation_name=audit_context.operation_name,
                target_kind=audit_context.target_kind,
                target_id=target_id,
                status_code=audit_context.status_code,
            )
        )
        log_event = self._log_event_builder.build_security_event(
            security_event=security_event,
            persistence_priority=LogPersistencePriority.AUDIT_CRITICAL,
        )
        orm_record = DatabaseLogWriter.build_orm_record(log_event)
        LogRecordRepositoryImpl(self._read_sqlalchemy_session(session)).add_records([orm_record])
        return security_event

    def _emit_post_commit_audit_metric(
        self,
        security_event: SecurityEventEnvelope | None,
    ) -> None:
        """在事务提交成功后记录身份审计低基数安全指标，并隔离非关键指标异常。"""

        if security_event is None:
            return
        try:
            metrics_registry = self.get_metrics_registry()
            if metrics_registry is None:
                return
            metrics_registry.record_security_event(
                SecurityEventMetric(
                    event_type=SecurityEventType(security_event.header.event_type),
                    decision=security_event.header.decision,
                    severity=security_event.header.severity,
                )
            )
        except Exception as exc:
            self._logger.warning(
                "身份变更事务提交后上报安全指标失败，已忽略：error_type=%s",
                type(exc).__name__,
            )
