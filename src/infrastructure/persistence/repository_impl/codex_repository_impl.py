"""Codex 控制面 SQLAlchemy 仓储实现。"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Final, cast
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from src.application.ports.codex_agent_credential_repository_port import (
    CodexAgentCredentialRepositoryPort,
)
from src.application.ports.codex_approval_repository_port import CodexApprovalRepositoryPort
from src.application.ports.codex_command_outbox_repository_port import (
    CodexCommandOutboxRepositoryPort,
)
from src.application.ports.codex_device_authorization_audit_repository_port import (
    CodexDeviceAuthorizationAuditRepositoryPort,
)
from src.application.ports.codex_device_key_repository_port import CodexDeviceKeyRepositoryPort
from src.application.ports.codex_host_repository_port import CodexHostRepositoryPort
from src.application.ports.codex_operation_repository_port import CodexOperationRepositoryPort
from src.application.ports.codex_thread_repository_port import CodexThreadRepositoryPort
from src.application.ports.codex_workspace_repository_port import CodexWorkspaceRepositoryPort
from src.core.codex_contract.agent_device_auth_contract import (
    AgentDevicePrincipal,
    CodexAgentCredentialIssue,
)
from src.core.codex_contract.approval_contract import CodexApprovalAuditSnapshot
from src.core.codex_contract.command_outbox_contract import (
    CodexCommandOutboxSnapshot,
    CodexCommandOutboxState,
)
from src.core.codex_contract.device_authorization_audit_contract import (
    DeviceAuthorizationAuditSnapshot,
)
from src.core.codex_contract.device_authorization_contract import (
    DeviceAuthorizationDecision,
)
from src.core.codex_contract.device_key_contract import CodexDeviceKeySnapshot, DeviceKeyState
from src.core.codex_contract.host_contract import (
    CodexHostCapabilities,
    CodexHostCompatibilityDetail,
    CodexHostCompatibilityObservationDetail,
    CodexHostCompatibilityState,
    CodexHostDisconnectObservationDetail,
    CodexHostDoctorDetail,
    CodexHostHeartbeatObservationDetail,
    CodexHostHelloObservationDetail,
    CodexHostObservation,
    CodexHostSnapshot,
    CodexHostUpdateDetail,
)
from src.core.codex_contract.operation_contract import (
    CodexControlOperationSnapshot,
    CodexOperationProjection,
)
from src.core.codex_contract.thread_contract import (
    CodexActiveTurnUpdateMode,
    CodexConversationCursor,
    CodexConversationCursorDetail,
    CodexConversationListQuery,
    CodexConversationPage,
    CodexThreadIndexSnapshot,
    CodexThreadRuntimeStateUpdate,
    CodexThreadStatus,
    CodexThreadTitleSource,
)
from src.core.codex_contract.turn_runtime_contract import CodexTurnPhase, CodexTurnRuntime
from src.core.codex_contract.workspace_contract import (
    CodexWorkspaceExecutionPreferences,
    CodexWorkspaceSnapshot,
)
from src.core.cryptography_contract.aead_envelope_contract import (
    AeadAlgorithm,
    AeadEnvelope,
)
from src.core.worktree_contract.worktree_contract import GitWorktreePolicy
from src.domain.codex.host_status import CodexHostStatus, CodexOperationStatus
from src.domain.codex.operation_state_policy import CodexOperationStatePolicy
from src.infrastructure.persistence.orm_model.codex_agent_credential_orm_model import (
    CodexAgentCredentialOrmModel,
)
from src.infrastructure.persistence.orm_model.codex_approval_audit_orm_model import (
    CodexApprovalAuditOrmModel,
)
from src.infrastructure.persistence.orm_model.codex_command_outbox_orm_model import (
    CodexCommandOutboxOrmModel,
)
from src.infrastructure.persistence.orm_model.codex_control_operation_orm_model import (
    CodexControlOperationOrmModel,
)
from src.infrastructure.persistence.orm_model.codex_device_authorization_audit_orm_model import (
    CodexDeviceAuthorizationAuditOrmModel,
)
from src.infrastructure.persistence.orm_model.codex_host_device_key_orm_model import (
    CodexHostDeviceKeyOrmModel,
)
from src.infrastructure.persistence.orm_model.codex_host_orm_model import CodexHostOrmModel
from src.infrastructure.persistence.orm_model.codex_thread_index_orm_model import (
    CodexThreadIndexOrmModel,
)
from src.infrastructure.persistence.orm_model.codex_workspace_orm_model import (
    CodexWorkspaceOrmModel,
)

CODEX_TITLE_PROMOTION_SOURCES: Final[
    dict[CodexThreadTitleSource, tuple[CodexThreadTitleSource, ...]]
] = {
    CodexThreadTitleSource.MANUAL: (
        CodexThreadTitleSource.NEW_CONVERSATION,
        CodexThreadTitleSource.FIRST_USER_MESSAGE,
        CodexThreadTitleSource.APP_SERVER,
        CodexThreadTitleSource.MANUAL,
    ),
    CodexThreadTitleSource.APP_SERVER: (
        CodexThreadTitleSource.NEW_CONVERSATION,
        CodexThreadTitleSource.FIRST_USER_MESSAGE,
        CodexThreadTitleSource.APP_SERVER,
    ),
    CodexThreadTitleSource.FIRST_USER_MESSAGE: (CodexThreadTitleSource.NEW_CONVERSATION,),
    CodexThreadTitleSource.NEW_CONVERSATION: (),
}


class CodexRepositoryDatetimeConverter:
    """集中恢复数据库返回的 UTC 时间。"""

    @staticmethod
    def normalize_required(value: datetime) -> datetime:
        """将数据库时间恢复为 UTC 时区感知时间。"""

        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @classmethod
    def normalize_optional(cls, value: datetime | None) -> datetime | None:
        """将可空数据库时间恢复为 UTC。"""

        return None if value is None else cls.normalize_required(value)


class CodexHostRepositoryImpl(CodexHostRepositoryPort):
    """Codex 主机仓储实现。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_by_owner(self, owner_subject_id: str) -> list[CodexHostSnapshot]:
        statement = (
            select(CodexHostOrmModel)
            .where(
                CodexHostOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.revoked_at.is_(None),
            )
            .order_by(CodexHostOrmModel.updated_at.desc())
        )
        return [self._to_snapshot(row) for row in self._session.scalars(statement).all()]

    def list_all(self) -> list[CodexHostSnapshot]:
        statement = select(CodexHostOrmModel).order_by(CodexHostOrmModel.updated_at.desc())
        return [self._to_snapshot(row) for row in self._session.scalars(statement).all()]

    def count_active_by_owner(self, owner_subject_id: str) -> int:
        statement = (
            select(func.count())
            .select_from(CodexHostOrmModel)
            .where(
                CodexHostOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.revoked_at.is_(None),
            )
        )
        return int(self._session.scalar(statement) or 0)

    def get_by_id_and_owner(
        self,
        host_id: UUID,
        owner_subject_id: str,
    ) -> CodexHostSnapshot | None:
        statement = select(CodexHostOrmModel).where(
            CodexHostOrmModel.host_id == host_id,
            CodexHostOrmModel.owner_subject_id == owner_subject_id,
            CodexHostOrmModel.revoked_at.is_(None),
        )
        row = self._session.scalars(statement).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def add(self, snapshot: CodexHostSnapshot) -> None:
        self._session.add(
            CodexHostOrmModel(
                host_id=snapshot.host_id,
                owner_subject_id=snapshot.owner_subject_id,
                display_name=snapshot.display_name,
                platform=snapshot.platform,
                agent_version=snapshot.agent_version,
                codex_version=snapshot.codex_version,
                agent_protocol_version=snapshot.agent_protocol_version,
                app_server_schema_digest=snapshot.app_server_schema_digest,
                status=snapshot.status,
                capabilities=self._capabilities_payload(
                    snapshot.capabilities, snapshot.doctor, snapshot.update,snapshot.compatibility
                ),
                compatibility_state=snapshot.compatibility.state.value,
                compatibility_reason_code=snapshot.compatibility.reason_code,
                last_seen_at=snapshot.last_seen_at,
                revoked_at=snapshot.revoked_at,
                created_at=snapshot.created_at,
                updated_at=snapshot.updated_at,
                version=snapshot.version,
            )
        )

    def save(self, snapshot: CodexHostSnapshot) -> None:
        """更新已经存在的主机快照。"""

        self._session.merge(
            CodexHostOrmModel(
                host_id=snapshot.host_id,
                owner_subject_id=snapshot.owner_subject_id,
                display_name=snapshot.display_name,
                platform=snapshot.platform,
                agent_version=snapshot.agent_version,
                codex_version=snapshot.codex_version,
                agent_protocol_version=snapshot.agent_protocol_version,
                app_server_schema_digest=snapshot.app_server_schema_digest,
                status=snapshot.status,
                capabilities=self._capabilities_payload(
                    snapshot.capabilities, snapshot.doctor, snapshot.update,snapshot.compatibility
                ),
                compatibility_state=snapshot.compatibility.state.value,
                compatibility_reason_code=snapshot.compatibility.reason_code,
                last_seen_at=snapshot.last_seen_at,
                revoked_at=snapshot.revoked_at,
                created_at=snapshot.created_at,
                updated_at=snapshot.updated_at,
                version=snapshot.version,
            )
        )

    def apply_observation(
        self,
        observation: CodexHostObservation,
    ) -> CodexHostSnapshot | None:
        """字段级写入运行观测，不增长用户配置版本。"""

        detail = observation.detail
        conditions = (
            CodexHostOrmModel.host_id == observation.header.host_id,
            CodexHostOrmModel.owner_subject_id == observation.header.owner_subject_id,
            CodexHostOrmModel.revoked_at.is_(None),
        )
        statement = update(CodexHostOrmModel).where(*conditions)
        if isinstance(
            detail, (CodexHostHelloObservationDetail, CodexHostHeartbeatObservationDetail)
        ):
            statement = statement.where(
                or_(
                    CodexHostOrmModel.last_seen_at.is_(None),
                    CodexHostOrmModel.last_seen_at <= observation.header.observed_at,
                )
            )
        if isinstance(detail, CodexHostHelloObservationDetail):
            statement = statement.values(
                agent_version=detail.agent_version,
                codex_version=detail.codex_version,
                agent_protocol_version=detail.agent_protocol_version,
                app_server_schema_digest=detail.app_server_schema_digest,
                status=CodexHostStatus.ONLINE.value,
                capabilities=self._capabilities_payload(
                    detail.capabilities, detail.doctor, detail.update
                ),
                last_seen_at=observation.header.observed_at,
                updated_at=CodexHostOrmModel.updated_at,
            )
        elif isinstance(detail, CodexHostCompatibilityObservationDetail):
            current=self._session.scalar(select(CodexHostOrmModel.capabilities).where(*conditions).with_for_update())
            if current is None:
                return None
            payload=dict(current)
            payload["authorization"]=detail.compatibility.model_dump(mode="json",exclude={"state","reason_code"})
            statement = statement.values(
                capabilities=payload,
                compatibility_state=detail.compatibility.state.value,
                compatibility_reason_code=detail.compatibility.reason_code,
                updated_at=CodexHostOrmModel.updated_at,
            )
        elif isinstance(detail, CodexHostHeartbeatObservationDetail):
            statement = statement.values(
                status=CodexHostStatus.ONLINE.value,
                last_seen_at=observation.header.observed_at,
                updated_at=CodexHostOrmModel.updated_at,
            )
        elif isinstance(detail, CodexHostDisconnectObservationDetail):
            statement = statement.where(
                or_(
                    CodexHostOrmModel.last_seen_at.is_(None),
                    CodexHostOrmModel.last_seen_at <= detail.connection_started_at,
                )
            ).values(
                status=CodexHostStatus.OFFLINE.value,
                last_seen_at=detail.connection_started_at,
                updated_at=CodexHostOrmModel.updated_at,
            )
        else:
            raise ValueError("主机运行观测类型不受支持。")
        result = cast(
            CursorResult[tuple[object, ...]],
            self._session.execute(statement),
        )
        if int(result.rowcount or 0) != 1:
            return None
        return self.get_by_id_and_owner(
            observation.header.host_id,
            observation.header.owner_subject_id,
        )

    def rename_if_version(
        self,
        *,
        host_id: UUID,
        owner_subject_id: str,
        expected_version: int,
        display_name: str,
        updated_at: datetime,
    ) -> CodexHostSnapshot | None:
        """以数据库 CAS 原子更新主机显示名。"""

        result = cast(
            CursorResult[tuple[object, ...]],
            self._session.execute(
                update(CodexHostOrmModel)
                .where(
                    CodexHostOrmModel.host_id == host_id,
                    CodexHostOrmModel.owner_subject_id == owner_subject_id,
                    CodexHostOrmModel.revoked_at.is_(None),
                    CodexHostOrmModel.version == expected_version,
                )
                .values(
                    display_name=display_name,
                    updated_at=updated_at,
                    version=expected_version + 1,
                )
            ),
        )
        if int(result.rowcount or 0) != 1:
            return None
        return self.get_by_id_and_owner(host_id, owner_subject_id)

    def revoke_if_version(
        self,
        *,
        host_id: UUID,
        owner_subject_id: str,
        expected_version: int,
        revoked_at: datetime,
    ) -> CodexHostSnapshot | None:
        """以数据库 CAS 原子撤销主机生命周期。"""

        result = cast(
            CursorResult[tuple[object, ...]],
            self._session.execute(
                update(CodexHostOrmModel)
                .where(
                    CodexHostOrmModel.host_id == host_id,
                    CodexHostOrmModel.owner_subject_id == owner_subject_id,
                    CodexHostOrmModel.revoked_at.is_(None),
                    CodexHostOrmModel.version == expected_version,
                )
                .values(
                    status=CodexHostStatus.REVOKED.value,
                    revoked_at=revoked_at,
                    updated_at=revoked_at,
                    version=expected_version + 1,
                )
            ),
        )
        if int(result.rowcount or 0) != 1:
            return None
        statement = select(CodexHostOrmModel).where(
            CodexHostOrmModel.host_id == host_id,
            CodexHostOrmModel.owner_subject_id == owner_subject_id,
        )
        row = self._session.scalars(statement).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def _to_snapshot(self, row: CodexHostOrmModel) -> CodexHostSnapshot:
        capabilities = dict(row.capabilities)
        authorization=capabilities.pop("authorization",{})
        health = capabilities.pop("runtime_health", {})
        health = health if isinstance(health, dict) else {}
        return CodexHostSnapshot(
            host_id=row.host_id,
            owner_subject_id=row.owner_subject_id,
            display_name=row.display_name,
            platform=row.platform,
            agent_version=row.agent_version,
            codex_version=row.codex_version,
            agent_protocol_version=row.agent_protocol_version,
            app_server_schema_digest=row.app_server_schema_digest,
            status=row.status,
            capabilities=CodexHostCapabilities.model_validate(capabilities),
            doctor=CodexHostDoctorDetail.model_validate(health.get("doctor", {})),
            update=CodexHostUpdateDetail.model_validate(health.get("update", {})),
            compatibility=CodexHostCompatibilityDetail.model_validate({
                **(authorization if isinstance(authorization,dict) else {}),
                "state":CodexHostCompatibilityState(row.compatibility_state),
                "reason_code":row.compatibility_reason_code,
            }),
            last_seen_at=CodexRepositoryDatetimeConverter.normalize_optional(row.last_seen_at),
            revoked_at=CodexRepositoryDatetimeConverter.normalize_optional(row.revoked_at),
            created_at=CodexRepositoryDatetimeConverter.normalize_required(row.created_at),
            updated_at=CodexRepositoryDatetimeConverter.normalize_required(row.updated_at),
            version=row.version,
        )

    @staticmethod
    def _capabilities_payload(
        capabilities: CodexHostCapabilities,
        doctor: CodexHostDoctorDetail,
        update_status: CodexHostUpdateDetail,
        compatibility:CodexHostCompatibilityDetail|None=None,
    ) -> dict[str, JsonValue]:
        payload = capabilities.model_dump(mode="json")
        if compatibility is not None:
            payload["authorization"]=compatibility.model_dump(mode="json",exclude={"state","reason_code"})
        payload["runtime_health"] = {
            "doctor": doctor.model_dump(mode="json"),
            "update": update_status.model_dump(mode="json"),
        }
        return cast(dict[str, JsonValue], payload)


class CodexAgentCredentialRepositoryImpl(CodexAgentCredentialRepositoryPort):
    """设备凭据摘要与主机所有权联合验证。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def find_active_principal_by_digest(
        self,
        token_digest: str,
    ) -> AgentDevicePrincipal | None:
        statement = (
            select(CodexAgentCredentialOrmModel, CodexHostOrmModel.owner_subject_id)
            .join(
                CodexHostOrmModel,
                CodexHostOrmModel.host_id == CodexAgentCredentialOrmModel.host_id,
            )
            .where(
                CodexAgentCredentialOrmModel.token_digest == token_digest,
                CodexAgentCredentialOrmModel.status == "active",
                CodexAgentCredentialOrmModel.revoked_at.is_(None),
                CodexHostOrmModel.revoked_at.is_(None),
            )
        )
        row = self._session.execute(statement).one_or_none()
        if row is None:
            return None
        credential, owner_subject_id = row
        return AgentDevicePrincipal(
            credential_id=str(credential.credential_id),
            host_id=str(credential.host_id),
            owner_subject_id=str(owner_subject_id),
        )

    def add(self, issue: CodexAgentCredentialIssue) -> None:
        self._session.add(
            CodexAgentCredentialOrmModel(
                credential_id=issue.credential_id,
                host_id=issue.host_id,
                token_digest=issue.token_digest,
                key_id=issue.key_id,
                status=issue.status,
                issued_at=issue.issued_at,
                expires_at=issue.expires_at,
            )
        )

    def rotate(
        self,
        credential_id: UUID,
        issue: CodexAgentCredentialIssue,
        rotated_at: datetime,
    ) -> bool:
        row = self._session.get(CodexAgentCredentialOrmModel, credential_id)
        if row is None or row.status != "active" or row.revoked_at is not None:
            return False
        row.status = "rotated"
        row.rotated_at = rotated_at
        self.add(issue)
        return True

    def revoke(self, credential_id: UUID, revoked_at: datetime) -> bool:
        row = self._session.get(CodexAgentCredentialOrmModel, credential_id)
        if row is None or row.status != "active" or row.revoked_at is not None:
            return False
        row.status = "revoked"
        row.revoked_at = revoked_at
        return True


class CodexDeviceKeyRepositoryImpl(CodexDeviceKeyRepositoryPort):
    """设备公钥仓储实现。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, snapshot: CodexDeviceKeySnapshot) -> None:
        self._session.add(CodexHostDeviceKeyOrmModel(**snapshot.model_dump()))

    def save(self, snapshot: CodexDeviceKeySnapshot) -> None:
        self._session.merge(CodexHostDeviceKeyOrmModel(**snapshot.model_dump()))

    def get_by_key_and_host(
        self,
        key_id: UUID,
        host_id: UUID,
    ) -> CodexDeviceKeySnapshot | None:
        row = self._session.scalars(
            select(CodexHostDeviceKeyOrmModel)
            .where(
                CodexHostDeviceKeyOrmModel.key_id == key_id,
                CodexHostDeviceKeyOrmModel.host_id == host_id,
            )
            .with_for_update()
        ).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def get_by_enrollment(self, enrollment_id: UUID) -> CodexDeviceKeySnapshot | None:
        row = self._session.scalars(
            select(CodexHostDeviceKeyOrmModel)
            .where(CodexHostDeviceKeyOrmModel.enrollment_id == enrollment_id)
            .with_for_update()
        ).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def list_by_host_and_owner(
        self,
        host_id: UUID,
        owner_subject_id: str,
    ) -> list[CodexDeviceKeySnapshot]:
        rows = self._session.scalars(
            select(CodexHostDeviceKeyOrmModel).where(
                CodexHostDeviceKeyOrmModel.host_id == host_id,
                CodexHostDeviceKeyOrmModel.owner_subject_id == owner_subject_id,
            )
        ).all()
        return [self._to_snapshot(row) for row in rows]

    def list_unconnected_created_before(
        self,
        *,
        created_before: datetime,
        limit: int,
    ) -> list[CodexDeviceKeySnapshot]:
        """读取过期未完成身份，含已批准但从未连接的孤立主机。"""

        statement = (
            select(CodexHostDeviceKeyOrmModel)
            .join(
                CodexHostOrmModel, CodexHostOrmModel.host_id == CodexHostDeviceKeyOrmModel.host_id
            )
            .where(
                or_(
                    CodexHostDeviceKeyOrmModel.state == DeviceKeyState.PENDING.value,
                    and_(
                        CodexHostDeviceKeyOrmModel.state == DeviceKeyState.ACTIVE.value,
                        CodexHostOrmModel.last_seen_at.is_(None),
                    ),
                ),
                CodexHostDeviceKeyOrmModel.created_at <= created_before,
            )
            .order_by(CodexHostDeviceKeyOrmModel.created_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return [self._to_snapshot(row) for row in self._session.scalars(statement).all()]

    def revoke_all_by_host_and_owner(
        self,
        *,
        host_id: UUID,
        owner_subject_id: str,
        revoked_at: datetime,
    ) -> int:
        result = cast(
            CursorResult[tuple[object, ...]],
            self._session.execute(
                update(CodexHostDeviceKeyOrmModel)
                .where(
                    CodexHostDeviceKeyOrmModel.host_id == host_id,
                    CodexHostDeviceKeyOrmModel.owner_subject_id == owner_subject_id,
                    CodexHostDeviceKeyOrmModel.revoked_at.is_(None),
                )
                .values(
                    state=DeviceKeyState.REVOKED.value,
                    revoked_at=revoked_at,
                    updated_at=revoked_at,
                    version=CodexHostDeviceKeyOrmModel.version + 1,
                )
            ),
        )
        return int(result.rowcount or 0)

    def _to_snapshot(self, row: CodexHostDeviceKeyOrmModel) -> CodexDeviceKeySnapshot:
        return CodexDeviceKeySnapshot(
            key_id=row.key_id,
            enrollment_id=row.enrollment_id,
            host_id=row.host_id,
            owner_subject_id=row.owner_subject_id,
            public_key=row.public_key,
            fingerprint=row.fingerprint,
            state=DeviceKeyState(row.state),
            version=row.version,
            activated_at=CodexRepositoryDatetimeConverter.normalize_optional(row.activated_at),
            revoked_at=CodexRepositoryDatetimeConverter.normalize_optional(row.revoked_at),
            retire_after=CodexRepositoryDatetimeConverter.normalize_optional(row.retire_after),
            created_at=CodexRepositoryDatetimeConverter.normalize_required(row.created_at),
            updated_at=CodexRepositoryDatetimeConverter.normalize_required(row.updated_at),
        )


class CodexDeviceAuthorizationAuditRepositoryImpl(CodexDeviceAuthorizationAuditRepositoryPort):
    """设备授权审计仓储实现。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, snapshot: DeviceAuthorizationAuditSnapshot) -> None:
        self._session.add(CodexDeviceAuthorizationAuditOrmModel(**snapshot.model_dump()))

    def get_approval(self, enrollment_id: UUID) -> DeviceAuthorizationAuditSnapshot | None:
        row = self._session.scalars(
            select(CodexDeviceAuthorizationAuditOrmModel)
            .where(
                CodexDeviceAuthorizationAuditOrmModel.enrollment_id == enrollment_id,
                CodexDeviceAuthorizationAuditOrmModel.decision
                == DeviceAuthorizationDecision.APPROVE.value,
            )
            .order_by(CodexDeviceAuthorizationAuditOrmModel.occurred_at.desc())
            .limit(1)
        ).first()
        if row is None:
            return None
        return DeviceAuthorizationAuditSnapshot(
            audit_id=row.audit_id,
            enrollment_id=row.enrollment_id,
            host_id=row.host_id,
            owner_subject_id=row.owner_subject_id,
            decision=DeviceAuthorizationDecision.APPROVE,
            idempotency_key=row.idempotency_key,
            occurred_at=CodexRepositoryDatetimeConverter.normalize_required(row.occurred_at),
        )

    def get_by_enrollment_and_idempotency_key(
        self,
        *,
        enrollment_id: UUID,
        idempotency_key: str,
    ) -> DeviceAuthorizationAuditSnapshot | None:
        row = self._session.scalars(
            select(CodexDeviceAuthorizationAuditOrmModel).where(
                CodexDeviceAuthorizationAuditOrmModel.enrollment_id == enrollment_id,
                CodexDeviceAuthorizationAuditOrmModel.idempotency_key == idempotency_key,
            )
        ).one_or_none()
        if row is None:
            return None
        return DeviceAuthorizationAuditSnapshot(
            audit_id=row.audit_id,
            enrollment_id=row.enrollment_id,
            host_id=row.host_id,
            owner_subject_id=row.owner_subject_id,
            decision=DeviceAuthorizationDecision(row.decision),
            idempotency_key=row.idempotency_key,
            occurred_at=CodexRepositoryDatetimeConverter.normalize_required(row.occurred_at),
        )


class CodexWorkspaceRepositoryImpl(CodexWorkspaceRepositoryPort):
    """Codex 工作区仓储实现。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_by_host_and_owner(
        self,
        host_id: UUID,
        owner_subject_id: str,
        *,
        include_disabled: bool = False,
    ) -> list[CodexWorkspaceSnapshot]:
        statement = (
            select(CodexWorkspaceOrmModel)
            .join(
                CodexHostOrmModel,
                CodexHostOrmModel.host_id == CodexWorkspaceOrmModel.host_id,
            )
            .where(
                CodexWorkspaceOrmModel.host_id == host_id,
                CodexWorkspaceOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.revoked_at.is_(None),
            )
            .order_by(
                CodexWorkspaceOrmModel.is_pinned.desc(),
                CodexWorkspaceOrmModel.updated_at.desc(),
                CodexWorkspaceOrmModel.workspace_id.desc(),
            )
        )
        if not include_disabled:
            statement = statement.where(
                CodexWorkspaceOrmModel.enabled.is_(True),
                CodexWorkspaceOrmModel.retired_at.is_(None),
            )
        return [self._to_snapshot(row) for row in self._session.scalars(statement).all()]

    def count_enabled_by_host_and_owner(
        self,
        host_id: UUID,
        owner_subject_id: str,
    ) -> int:
        statement = (
            select(func.count())
            .select_from(CodexWorkspaceOrmModel)
            .join(
                CodexHostOrmModel,
                CodexHostOrmModel.host_id == CodexWorkspaceOrmModel.host_id,
            )
            .where(
                CodexWorkspaceOrmModel.host_id == host_id,
                CodexWorkspaceOrmModel.owner_subject_id == owner_subject_id,
                CodexWorkspaceOrmModel.enabled.is_(True),
                CodexHostOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.revoked_at.is_(None),
            )
        )
        return int(self._session.scalar(statement) or 0)

    def get_by_id_and_owner(
        self,
        workspace_id: UUID,
        owner_subject_id: str,
        *,
        include_disabled: bool = False,
    ) -> CodexWorkspaceSnapshot | None:
        statement = (
            select(CodexWorkspaceOrmModel)
            .join(
                CodexHostOrmModel,
                CodexHostOrmModel.host_id == CodexWorkspaceOrmModel.host_id,
            )
            .where(
                CodexWorkspaceOrmModel.workspace_id == workspace_id,
                CodexWorkspaceOrmModel.owner_subject_id == owner_subject_id,
                CodexWorkspaceOrmModel.retired_at.is_(None),
                CodexHostOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.revoked_at.is_(None),
            )
        )
        if not include_disabled:
            statement = statement.where(CodexWorkspaceOrmModel.enabled.is_(True))
        row = self._session.scalars(statement).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def get_by_agent_key_and_owner(
        self,
        host_id: UUID,
        agent_workspace_key: str,
        owner_subject_id: str,
    ) -> CodexWorkspaceSnapshot | None:
        statement = (
            select(CodexWorkspaceOrmModel)
            .join(
                CodexHostOrmModel,
                CodexHostOrmModel.host_id == CodexWorkspaceOrmModel.host_id,
            )
            .where(
                CodexWorkspaceOrmModel.host_id == host_id,
                CodexWorkspaceOrmModel.agent_workspace_key == agent_workspace_key,
                CodexWorkspaceOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.revoked_at.is_(None),
            )
        )
        row = self._session.scalars(statement).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def add(self, snapshot: CodexWorkspaceSnapshot) -> None:
        self._session.add(
            CodexWorkspaceOrmModel(
                workspace_id=snapshot.workspace_id,
                host_id=snapshot.host_id,
                owner_subject_id=snapshot.owner_subject_id,
                agent_workspace_key=snapshot.agent_workspace_key,
                display_name=snapshot.display_name,
                repo_fingerprint=snapshot.repo_fingerprint,
                default_branch=snapshot.default_branch,
                worktree_policy=snapshot.worktree_policy.model_dump(mode="json"),
                execution_preferences=snapshot.execution_preferences.model_dump(mode="json"),
                is_pinned=snapshot.is_pinned,
                enabled=snapshot.enabled,
                retired_at=snapshot.retired_at,
                created_at=snapshot.created_at,
                updated_at=snapshot.updated_at,
                version=snapshot.version,
            )
        )

    def save(self, snapshot: CodexWorkspaceSnapshot) -> None:
        """更新已经存在的工作区索引。"""

        self._session.merge(
            CodexWorkspaceOrmModel(
                **snapshot.model_dump(exclude={"worktree_policy", "execution_preferences"}),
                worktree_policy=snapshot.worktree_policy.model_dump(mode="json"),
                execution_preferences=snapshot.execution_preferences.model_dump(mode="json"),
            )
        )

    def _to_snapshot(self, row: CodexWorkspaceOrmModel) -> CodexWorkspaceSnapshot:
        return CodexWorkspaceSnapshot(
            workspace_id=row.workspace_id,
            host_id=row.host_id,
            owner_subject_id=row.owner_subject_id,
            agent_workspace_key=row.agent_workspace_key,
            display_name=row.display_name,
            repo_fingerprint=row.repo_fingerprint,
            default_branch=row.default_branch,
            worktree_policy=GitWorktreePolicy.model_validate(row.worktree_policy),
            execution_preferences=CodexWorkspaceExecutionPreferences.model_validate(
                row.execution_preferences
            ),
            is_pinned=row.is_pinned,
            enabled=row.enabled,
            retired_at=CodexRepositoryDatetimeConverter.normalize_optional(row.retired_at),
            created_at=CodexRepositoryDatetimeConverter.normalize_required(row.created_at),
            updated_at=CodexRepositoryDatetimeConverter.normalize_required(row.updated_at),
            version=row.version,
        )


class CodexThreadRepositoryImpl(CodexThreadRepositoryPort):
    """Codex 线程索引仓储实现。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_page_by_host_and_owner(
        self,
        host_id: UUID,
        owner_subject_id: str,
        query: CodexConversationListQuery,
    ) -> CodexConversationPage:
        conditions = [
            CodexThreadIndexOrmModel.host_id == host_id,
            CodexThreadIndexOrmModel.owner_subject_id == owner_subject_id,
            CodexThreadIndexOrmModel.archived.is_(query.archived),
            CodexHostOrmModel.owner_subject_id == owner_subject_id,
            CodexHostOrmModel.revoked_at.is_(None),
            CodexWorkspaceOrmModel.enabled.is_(True),
        ]
        if query.workspace_id is not None:
            conditions.append(CodexThreadIndexOrmModel.workspace_id == query.workspace_id)
        if query.search_term is not None:
            pattern = f"%{query.search_term.strip()}%"
            # 搜索边界只允许命中服务端维护的 thread 标题；正文、工作区名称和分支
            # 都不是会话标题，不能借由列表查询暴露为搜索结果。
            conditions.append(CodexThreadIndexOrmModel.display_name.ilike(pattern))
        cursor = CodexConversationCursor.decode(query.cursor) if query.cursor else None
        if cursor is not None:
            if cursor.detail.query_digest != query.build_identity_digest():
                raise ValueError("会话分页游标与查询条件不匹配。")
            cursor_conditions = [
                and_(
                    CodexThreadIndexOrmModel.is_pinned == cursor.detail.is_pinned,
                    CodexThreadIndexOrmModel.recency_at < cursor.detail.recency_at,
                ),
                and_(
                    CodexThreadIndexOrmModel.is_pinned == cursor.detail.is_pinned,
                    CodexThreadIndexOrmModel.recency_at == cursor.detail.recency_at,
                    CodexThreadIndexOrmModel.created_at < cursor.detail.created_at,
                ),
                and_(
                    CodexThreadIndexOrmModel.is_pinned == cursor.detail.is_pinned,
                    CodexThreadIndexOrmModel.recency_at == cursor.detail.recency_at,
                    CodexThreadIndexOrmModel.created_at == cursor.detail.created_at,
                    CodexThreadIndexOrmModel.upstream_thread_id < cursor.detail.upstream_thread_id,
                ),
            ]
            if cursor.detail.is_pinned:
                cursor_conditions.insert(0, CodexThreadIndexOrmModel.is_pinned.is_(False))
            conditions.append(or_(*cursor_conditions))
        statement = (
            select(CodexThreadIndexOrmModel)
            .join(
                CodexHostOrmModel,
                CodexHostOrmModel.host_id == CodexThreadIndexOrmModel.host_id,
            )
            .join(
                CodexWorkspaceOrmModel,
                CodexWorkspaceOrmModel.workspace_id == CodexThreadIndexOrmModel.workspace_id,
            )
            .where(*conditions)
            .order_by(
                CodexThreadIndexOrmModel.is_pinned.desc(),
                CodexThreadIndexOrmModel.recency_at.desc(),
                CodexThreadIndexOrmModel.created_at.desc(),
                CodexThreadIndexOrmModel.upstream_thread_id.desc(),
            )
            .limit(query.limit + 1)
        )
        rows = list(self._session.scalars(statement).all())
        has_more = len(rows) > query.limit
        page_rows = rows[: query.limit]
        items = [self._to_snapshot(row) for row in page_rows]
        next_cursor = None
        if has_more and items:
            last = items[-1]
            next_cursor = CodexConversationCursor(
                detail=CodexConversationCursorDetail(
                    query_digest=query.build_identity_digest(),
                    is_pinned=last.is_pinned,
                    recency_at=last.recency_at,
                    created_at=last.created_at,
                    upstream_thread_id=last.upstream_thread_id,
                )
            ).encode()
        return CodexConversationPage(items=items, next_cursor=next_cursor)

    def get_by_upstream_id_and_owner(
        self,
        host_id: UUID,
        upstream_thread_id: str,
        owner_subject_id: str,
    ) -> CodexThreadIndexSnapshot | None:
        statement = (
            select(CodexThreadIndexOrmModel)
            .join(
                CodexHostOrmModel,
                CodexHostOrmModel.host_id == CodexThreadIndexOrmModel.host_id,
            )
            .join(
                CodexWorkspaceOrmModel,
                CodexWorkspaceOrmModel.workspace_id == CodexThreadIndexOrmModel.workspace_id,
            )
            .where(
                CodexThreadIndexOrmModel.host_id == host_id,
                CodexThreadIndexOrmModel.upstream_thread_id == upstream_thread_id,
                CodexThreadIndexOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.revoked_at.is_(None),
                CodexWorkspaceOrmModel.enabled.is_(True),
            )
        )
        row = self._session.scalars(statement).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def add(self, snapshot: CodexThreadIndexSnapshot) -> None:
        self._session.add(self._to_orm(snapshot))

    def save(self, snapshot: CodexThreadIndexSnapshot) -> None:
        """更新已经存在的线程索引。"""

        self._session.merge(self._to_orm(snapshot))

    def reconcile_execution(
        self,
        *,
        expected: CodexThreadIndexSnapshot,
        observed: CodexThreadIndexSnapshot,
        synchronized_at: datetime,
    ) -> CodexThreadIndexSnapshot | None:
        """CAS only execution fields; events received during a read take precedence."""

        previous = expected.turn_runtime
        conditions = [
            CodexThreadIndexOrmModel.host_id == expected.host_id,
            CodexThreadIndexOrmModel.upstream_thread_id == expected.upstream_thread_id,
            CodexThreadIndexOrmModel.owner_subject_id == expected.owner_subject_id,
            CodexThreadIndexOrmModel.status == expected.status.value,
            CodexThreadIndexOrmModel.active_turn_id == expected.active_turn_id,
        ]
        if previous is None:
            conditions.append(CodexThreadIndexOrmModel.runtime_turn_id.is_(None))
        else:
            conditions.extend(
                (
                    CodexThreadIndexOrmModel.runtime_turn_id == previous.turn_id,
                    CodexThreadIndexOrmModel.phase == previous.phase.value,
                    CodexThreadIndexOrmModel.lease_generation == previous.lease_generation,
                    CodexThreadIndexOrmModel.last_activity_at == previous.last_activity_at,
                    (
                        CodexThreadIndexOrmModel.lease_expires_at.is_(None)
                        if previous.lease_expires_at is None
                        else CodexThreadIndexOrmModel.lease_expires_at == previous.lease_expires_at
                    ),
                )
            )
        runtime = observed.turn_runtime
        values: dict[str, object] = {
            "status": observed.status.value,
            "active_turn_id": observed.active_turn_id,
            "recency_at": case(
                (
                    CodexThreadIndexOrmModel.recency_at < observed.recency_at,
                    observed.recency_at,
                ),
                else_=CodexThreadIndexOrmModel.recency_at,
            ),
            "updated_at": synchronized_at,
            "last_synced_at": synchronized_at,
        }
        if runtime is not None:
            values.update(
                runtime_turn_id=runtime.turn_id,
                phase=runtime.phase.value,
                last_activity_at=runtime.last_activity_at,
                stalled_reason=runtime.stalled_reason,
                lease_generation=runtime.lease_generation,
                lease_expires_at=runtime.lease_expires_at,
            )
        elif previous is not None:
            # A successful CAS may explicitly retire the runtime projection;
            # otherwise stale lease columns would survive a terminal read.
            values.update(
                runtime_turn_id=None,
                phase=None,
                last_activity_at=None,
                stalled_reason=None,
                lease_generation=0,
                lease_expires_at=None,
            )
        self._session.execute(update(CodexThreadIndexOrmModel).where(*conditions).values(**values))
        return self.get_by_upstream_id_and_owner(
            expected.host_id, expected.upstream_thread_id, expected.owner_subject_id
        )

    def advance_activity(
        self,
        *,
        host_id: UUID,
        upstream_thread_id: str,
        owner_subject_id: str,
        occurred_at: datetime,
    ) -> CodexThreadIndexSnapshot | None:
        """仅在事件时间更晚时推进会话活动时间。"""

        self._session.execute(
            update(CodexThreadIndexOrmModel)
            .where(
                CodexThreadIndexOrmModel.host_id == host_id,
                CodexThreadIndexOrmModel.upstream_thread_id == upstream_thread_id,
                CodexThreadIndexOrmModel.owner_subject_id == owner_subject_id,
                CodexThreadIndexOrmModel.recency_at < occurred_at,
            )
            .values(
                recency_at=occurred_at,
                updated_at=CodexThreadIndexOrmModel.updated_at,
            )
        )
        return self.get_by_upstream_id_and_owner(
            host_id,
            upstream_thread_id,
            owner_subject_id,
        )

    def promote_title(
        self,
        *,
        host_id: UUID,
        upstream_thread_id: str,
        owner_subject_id: str,
        display_name: str,
        source: CodexThreadTitleSource,
        updated_at: datetime,
    ) -> CodexThreadIndexSnapshot | None:
        """按冻结优先级原子提升会话标题，手工标题不会被覆盖。"""

        allowed_sources = CODEX_TITLE_PROMOTION_SOURCES[source]
        if allowed_sources:
            self._session.execute(
                update(CodexThreadIndexOrmModel)
                .where(
                    CodexThreadIndexOrmModel.host_id == host_id,
                    CodexThreadIndexOrmModel.upstream_thread_id == upstream_thread_id,
                    CodexThreadIndexOrmModel.owner_subject_id == owner_subject_id,
                    CodexThreadIndexOrmModel.title_source.in_(
                        tuple(item.value for item in allowed_sources)
                    ),
                )
                .values(
                    display_name=display_name,
                    title_source=source.value,
                    updated_at=updated_at,
                )
            )
        return self.get_by_upstream_id_and_owner(
            host_id,
            upstream_thread_id,
            owner_subject_id,
        )

    def apply_runtime_state(
        self,
        *,
        host_id: UUID,
        upstream_thread_id: str,
        owner_subject_id: str,
        state_update: CodexThreadRuntimeStateUpdate,
    ) -> CodexThreadIndexSnapshot | None:
        """字段级写入会话运行状态，不覆盖标题和活动时间。"""

        values: dict[str, object] = {
            "updated_at": state_update.synchronized_at,
            "last_synced_at": state_update.synchronized_at,
        }
        if state_update.status is not None:
            values["status"] = state_update.status.value
        if state_update.archived is not None:
            values["archived"] = state_update.archived
        if state_update.execution_settings is not None:
            values.update(state_update.execution_settings.model_dump())
        if state_update.active_turn_mode is CodexActiveTurnUpdateMode.SET:
            values["active_turn_id"] = state_update.active_turn_id
        elif state_update.active_turn_mode is CodexActiveTurnUpdateMode.CLEAR:
            values["active_turn_id"] = None
        self._session.execute(
            update(CodexThreadIndexOrmModel)
            .where(
                CodexThreadIndexOrmModel.host_id == host_id,
                CodexThreadIndexOrmModel.upstream_thread_id == upstream_thread_id,
                CodexThreadIndexOrmModel.owner_subject_id == owner_subject_id,
            )
            .values(**values)
        )
        return self.get_by_upstream_id_and_owner(
            host_id,
            upstream_thread_id,
            owner_subject_id,
        )

    def apply_turn_runtime(
        self,
        *,
        host_id: UUID,
        upstream_thread_id: str,
        owner_subject_id: str,
        runtime: CodexTurnRuntime,
        status: CodexThreadStatus,
        active_turn_mode: CodexActiveTurnUpdateMode,
        synchronized_at: datetime,
        expected_lease_generation: int | None,
    ) -> CodexThreadIndexSnapshot | None:
        """以租约代次作为条件写入 turn 运行态，拒绝旧 Agent 覆盖新状态。"""

        if runtime.thread_id != upstream_thread_id:
            raise ValueError("turn运行态与目标会话不一致。")
        conditions = [
            CodexThreadIndexOrmModel.host_id == host_id,
            CodexThreadIndexOrmModel.upstream_thread_id == upstream_thread_id,
            CodexThreadIndexOrmModel.owner_subject_id == owner_subject_id,
        ]
        if expected_lease_generation is None:
            conditions.append(
                or_(
                    CodexThreadIndexOrmModel.runtime_turn_id.is_(None),
                    and_(
                        CodexThreadIndexOrmModel.runtime_turn_id != runtime.turn_id,
                        CodexThreadIndexOrmModel.phase.in_(
                            (
                                CodexTurnPhase.COMPLETED.value,
                                CodexTurnPhase.FAILED.value,
                                CodexTurnPhase.INTERRUPTED.value,
                            )
                        ),
                    ),
                    CodexThreadIndexOrmModel.lease_generation < runtime.lease_generation,
                )
            )
        else:
            conditions.extend(
                (
                    CodexThreadIndexOrmModel.runtime_turn_id == runtime.turn_id,
                    CodexThreadIndexOrmModel.lease_generation == expected_lease_generation,
                )
            )
        values: dict[str, object] = {
            "runtime_turn_id": runtime.turn_id,
            "phase": runtime.phase.value,
            "last_activity_at": runtime.last_activity_at,
            "stalled_reason": runtime.stalled_reason,
            "lease_generation": runtime.lease_generation,
            "lease_expires_at": runtime.lease_expires_at,
            "status": status.value,
            "recency_at": case(
                (
                    CodexThreadIndexOrmModel.recency_at < runtime.last_activity_at,
                    runtime.last_activity_at,
                ),
                else_=CodexThreadIndexOrmModel.recency_at,
            ),
            "updated_at": synchronized_at,
            "last_synced_at": synchronized_at,
        }
        if active_turn_mode is CodexActiveTurnUpdateMode.SET:
            values["active_turn_id"] = runtime.turn_id
        elif active_turn_mode is CodexActiveTurnUpdateMode.CLEAR:
            values["active_turn_id"] = None
        result = cast(
            CursorResult[tuple[object, ...]],
            self._session.execute(
                update(CodexThreadIndexOrmModel).where(*conditions).values(**values)
            ),
        )
        if int(result.rowcount or 0) != 1:
            return None
        return self.get_by_upstream_id_and_owner(
            host_id,
            upstream_thread_id,
            owner_subject_id,
        )

    def list_active_turn_runtimes(
        self,
        *,
        host_id: UUID,
        owner_subject_id: str,
    ) -> tuple[CodexThreadIndexSnapshot, ...]:
        """读取当前 Agent 心跳可续租的非终态 turn。"""

        active_phases = (
            CodexTurnPhase.SUBMITTED.value,
            CodexTurnPhase.STARTING.value,
            CodexTurnPhase.RUNNING.value,
            CodexTurnPhase.AWAITING_APPROVAL.value,
        )
        rows = self._session.scalars(
            select(CodexThreadIndexOrmModel).where(
                CodexThreadIndexOrmModel.host_id == host_id,
                CodexThreadIndexOrmModel.owner_subject_id == owner_subject_id,
                CodexThreadIndexOrmModel.runtime_turn_id.is_not(None),
                CodexThreadIndexOrmModel.phase.in_(active_phases),
            )
        ).all()
        return tuple(self._to_snapshot(row) for row in rows)

    def list_stalled_turn_runtime_candidates(
        self,
        *,
        activity_before: datetime,
        lease_expired_before: datetime,
    ) -> tuple[CodexThreadIndexSnapshot, ...]:
        """读取同时满足租约过期和长时间无活动条件的非审批 turn。"""

        rows = self._session.scalars(
            select(CodexThreadIndexOrmModel).where(
                CodexThreadIndexOrmModel.runtime_turn_id.is_not(None),
                CodexThreadIndexOrmModel.phase.in_(
                    (
                        CodexTurnPhase.SUBMITTED.value,
                        CodexTurnPhase.STARTING.value,
                        CodexTurnPhase.RUNNING.value,
                    )
                ),
                CodexThreadIndexOrmModel.last_activity_at.is_not(None),
                CodexThreadIndexOrmModel.last_activity_at <= activity_before,
                CodexThreadIndexOrmModel.lease_expires_at.is_not(None),
                CodexThreadIndexOrmModel.lease_expires_at <= lease_expired_before,
            )
        ).all()
        return tuple(self._to_snapshot(row) for row in rows)

    @staticmethod
    def _to_orm(snapshot: CodexThreadIndexSnapshot) -> CodexThreadIndexOrmModel:
        """把可选 runtime 显式拆到索引列，避免持久化正文或租约 owner。"""

        runtime = snapshot.turn_runtime
        return CodexThreadIndexOrmModel(
            **snapshot.model_dump(exclude={"turn_runtime"}),
            runtime_turn_id=runtime.turn_id if runtime is not None else None,
            phase=runtime.phase.value if runtime is not None else None,
            last_activity_at=runtime.last_activity_at if runtime is not None else None,
            stalled_reason=runtime.stalled_reason if runtime is not None else None,
            lease_generation=runtime.lease_generation if runtime is not None else 0,
            lease_expires_at=runtime.lease_expires_at if runtime is not None else None,
        )

    def _to_snapshot(self, row: CodexThreadIndexOrmModel) -> CodexThreadIndexSnapshot:
        turn_runtime = None
        if (
            row.runtime_turn_id is not None
            and row.phase is not None
            and row.last_activity_at is not None
        ):
            turn_runtime = CodexTurnRuntime(
                turn_id=row.runtime_turn_id,
                thread_id=row.upstream_thread_id,
                phase=CodexTurnPhase(row.phase),
                last_activity_at=CodexRepositoryDatetimeConverter.normalize_required(
                    row.last_activity_at
                ),
                stalled_reason=row.stalled_reason,
                lease_generation=row.lease_generation,
                lease_expires_at=CodexRepositoryDatetimeConverter.normalize_optional(
                    row.lease_expires_at
                ),
            )
        return CodexThreadIndexSnapshot(
            thread_index_id=row.thread_index_id,
            host_id=row.host_id,
            workspace_id=row.workspace_id,
            owner_subject_id=row.owner_subject_id,
            upstream_thread_id=row.upstream_thread_id,
            display_name=row.display_name,
            title_source=CodexThreadTitleSource(row.title_source),
            model=row.model,
            model_provider=row.model_provider,
            reasoning_effort=row.reasoning_effort,
            status=CodexThreadStatus(row.status),
            active_turn_id=row.active_turn_id,
            turn_runtime=turn_runtime,
            archived=row.archived,
            is_pinned=row.is_pinned,
            source_kind=row.source_kind,
            created_at=CodexRepositoryDatetimeConverter.normalize_required(row.created_at),
            recency_at=CodexRepositoryDatetimeConverter.normalize_required(row.recency_at),
            updated_at=CodexRepositoryDatetimeConverter.normalize_required(row.updated_at),
            last_synced_at=CodexRepositoryDatetimeConverter.normalize_required(row.last_synced_at),
        )


class CodexOperationRepositoryImpl(CodexOperationRepositoryPort):
    """Codex 控制操作仓储实现。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_actor_and_idempotency_key(
        self,
        actor_subject_id: str,
        idempotency_key: str,
    ) -> CodexControlOperationSnapshot | None:
        statement = select(CodexControlOperationOrmModel).where(
            CodexControlOperationOrmModel.actor_subject_id == actor_subject_id,
            CodexControlOperationOrmModel.idempotency_key == idempotency_key,
        )
        row = self._session.scalars(statement).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def get_by_id_and_owner(
        self,
        operation_id: UUID,
        owner_subject_id: str,
    ) -> CodexControlOperationSnapshot | None:
        statement = select(CodexControlOperationOrmModel).where(
            CodexControlOperationOrmModel.operation_id == operation_id,
            CodexControlOperationOrmModel.owner_subject_id == owner_subject_id,
        )
        row = self._session.scalars(statement).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def get_by_host_and_command_id(
        self,
        host_id: UUID,
        command_id: UUID,
    ) -> CodexControlOperationSnapshot | None:
        statement = select(CodexControlOperationOrmModel).where(
            CodexControlOperationOrmModel.host_id == host_id,
            CodexControlOperationOrmModel.command_id == command_id,
        )
        row = self._session.scalars(statement).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def list_pending_by_host(
        self,
        host_id: UUID,
        statuses: list[str],
    ) -> list[CodexControlOperationSnapshot]:
        statement = select(CodexControlOperationOrmModel).where(
            CodexControlOperationOrmModel.host_id == host_id,
            CodexControlOperationOrmModel.status.in_(statuses),
        )
        return [self._to_snapshot(row) for row in self._session.scalars(statement).all()]

    def add(self, snapshot: CodexControlOperationSnapshot) -> None:
        payload = snapshot.model_dump(exclude={"created_at", "updated_at", "projection"})
        self._session.add(
            CodexControlOperationOrmModel(
                **payload,
                projection=(
                    snapshot.projection.model_dump(mode="json")
                    if snapshot.projection is not None
                    else None
                ),
                created_at=snapshot.created_at,
                updated_at=snapshot.updated_at,
            )
        )

    def save(
        self,
        snapshot: CodexControlOperationSnapshot,
        *,
        authoritative: bool = False,
    ) -> CodexControlOperationSnapshot:
        """只写状态相关字段，竞态失利时返回库中实际结果。"""

        model = CodexControlOperationOrmModel
        target = CodexOperationStatus(snapshot.status)
        allowed = CodexOperationStatePolicy.allowed_sources(target, authoritative=authoritative)
        result = self._session.execute(
            update(model)
            .where(
                model.operation_id == snapshot.operation_id,
                model.command_id == snapshot.command_id,
                model.owner_subject_id == snapshot.owner_subject_id,
                model.status.in_(allowed),
            )
            .values(
                status=target.value,
                thread_id=func.coalesce(model.thread_id, snapshot.thread_id),
                accepted_at=func.coalesce(model.accepted_at, snapshot.accepted_at),
                result_digest=func.coalesce(snapshot.result_digest, model.result_digest),
                error_code=snapshot.error_code,
                completed_at=snapshot.completed_at,
                updated_at=snapshot.updated_at,
            )
            .execution_options(synchronize_session=False)
        )
        changed = cast(int, getattr(result, "rowcount", 0)) == 1
        row = self._session.scalars(
            select(model)
            .where(model.operation_id == snapshot.operation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one()
        current = self._to_snapshot(row)
        if (
            not changed
            and authoritative
            and target in CodexOperationStatePolicy.TERMINAL
            and current.status in CodexOperationStatePolicy.TERMINAL
            and current.status != snapshot.status
        ):
            logging.getLogger(__name__).warning(
                "codex.operation.terminal_conflict",
                extra={
                    "operation_id": str(snapshot.operation_id),
                    "command_id": str(snapshot.command_id),
                    "current_status": current.status,
                    "incoming_status": snapshot.status,
                },
            )
        return current

    def _to_snapshot(
        self,
        row: CodexControlOperationOrmModel,
    ) -> CodexControlOperationSnapshot:
        return CodexControlOperationSnapshot(
            operation_id=row.operation_id,
            command_id=row.command_id,
            actor_subject_id=row.actor_subject_id,
            owner_subject_id=row.owner_subject_id,
            host_id=row.host_id,
            workspace_id=row.workspace_id,
            thread_id=row.thread_id,
            operation_type=row.operation_type,
            idempotency_key=row.idempotency_key,
            request_digest=row.request_digest,
            status=row.status,
            dispatch_attempt=row.dispatch_attempt,
            last_dispatched_at=CodexRepositoryDatetimeConverter.normalize_optional(
                row.last_dispatched_at
            ),
            ack_deadline_at=CodexRepositoryDatetimeConverter.normalize_optional(
                row.ack_deadline_at
            ),
            error_code=row.error_code,
            result_digest=row.result_digest,
            projection=(
                CodexOperationProjection.model_validate(row.projection)
                if row.projection is not None
                else None
            ),
            accepted_at=CodexRepositoryDatetimeConverter.normalize_optional(row.accepted_at),
            completed_at=CodexRepositoryDatetimeConverter.normalize_optional(row.completed_at),
            created_at=CodexRepositoryDatetimeConverter.normalize_required(row.created_at),
            updated_at=CodexRepositoryDatetimeConverter.normalize_required(row.updated_at),
        )


class CodexCommandOutboxRepositoryImpl(CodexCommandOutboxRepositoryPort):
    """加密 command outbox 仓储实现。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, snapshot: CodexCommandOutboxSnapshot) -> None:
        self._session.add(self._to_orm(snapshot))

    def save(
        self,
        snapshot: CodexCommandOutboxSnapshot,
        *,
        expected_version: int,
        expected_claimer: str | None = None,
    ) -> bool:
        model = CodexCommandOutboxOrmModel
        statement = update(model).where(
            model.command_id == snapshot.command_id,
            model.operation_id == snapshot.operation_id,
            model.version == expected_version,
            model.state.not_in((CodexCommandOutboxState.COMPLETED, CodexCommandOutboxState.FAILED)),
        )
        if expected_claimer is not None:
            statement = statement.where(
                model.state == CodexCommandOutboxState.CLAIMED,
                model.claimed_by == expected_claimer,
            )
        result = self._session.execute(
            statement.values(
                state=snapshot.state.value,
                route_epoch=snapshot.route_epoch,
                available_at=snapshot.available_at,
                claimed_by=None,
                claimed_at=None,
                accepted_at=snapshot.accepted_at,
                completed_at=snapshot.completed_at,
                last_error_code=snapshot.last_error_code,
                updated_at=snapshot.updated_at,
                version=model.version + 1,
            ).execution_options(synchronize_session=False)
        )
        return cast(int, getattr(result, "rowcount", 0)) == 1

    def get_by_command_id(
        self, command_id: UUID, *, for_update: bool = False
    ) -> CodexCommandOutboxSnapshot | None:
        statement = select(CodexCommandOutboxOrmModel).where(
            CodexCommandOutboxOrmModel.command_id == command_id
        )
        if for_update:
            statement = statement.with_for_update()
        row = self._session.scalars(statement.execution_options(populate_existing=True)).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def _claim(
        self, row: CodexCommandOutboxOrmModel, claimed_by: str, current_time: datetime
    ) -> CodexCommandOutboxSnapshot | None:
        model = CodexCommandOutboxOrmModel
        statement = (
            update(model)
            .where(
                model.command_id == row.command_id,
                model.version == row.version,
                model.state == row.state,
                model.claimed_by == row.claimed_by,
            )
            .values(
                state=CodexCommandOutboxState.CLAIMED.value,
                claimed_by=claimed_by,
                claimed_at=current_time,
                dispatch_attempt=model.dispatch_attempt + 1,
                updated_at=current_time,
                version=model.version + 1,
            )
            .returning(model)
            .execution_options(populate_existing=True, synchronize_session=False)
        )
        claimed = self._session.scalars(statement).one_or_none()
        return self._to_snapshot(claimed) if claimed is not None else None

    def claim_ready(
        self,
        *,
        claimed_by: str,
        current_time: datetime,
        stale_before: datetime,
        limit: int,
    ) -> list[CodexCommandOutboxSnapshot]:
        statement = (
            select(CodexCommandOutboxOrmModel)
            .where(
                or_(
                    and_(
                        CodexCommandOutboxOrmModel.state.in_(
                            (
                                CodexCommandOutboxState.PENDING.value,
                                CodexCommandOutboxState.DEFERRED.value,
                                CodexCommandOutboxState.ROUTED.value,
                            )
                        ),
                        CodexCommandOutboxOrmModel.available_at <= current_time,
                    ),
                    and_(
                        CodexCommandOutboxOrmModel.state == CodexCommandOutboxState.CLAIMED.value,
                        CodexCommandOutboxOrmModel.claimed_at <= stale_before,
                    ),
                ),
                CodexCommandOutboxOrmModel.expires_at > current_time,
            )
            .order_by(CodexCommandOutboxOrmModel.available_at.asc())
            .with_for_update(skip_locked=True)
            .limit(limit)
        )
        rows = list(self._session.scalars(statement).all())
        return [
            claimed for row in rows
            if (claimed := self._claim(row, claimed_by, current_time)) is not None
        ]

    def claim_by_command_id(
        self,
        *,
        command_id: UUID,
        claimed_by: str,
        current_time: datetime,
        route_epoch: int | None = None,
    ) -> CodexCommandOutboxSnapshot | None:
        model = CodexCommandOutboxOrmModel
        eligibility = (
            and_(model.state == CodexCommandOutboxState.ROUTED, model.route_epoch == route_epoch)
            if route_epoch is not None
            else and_(
                model.state.in_((CodexCommandOutboxState.PENDING, CodexCommandOutboxState.DEFERRED)),
                model.available_at <= current_time,
            )
        )
        row = self._session.scalars(
            select(model)
            .where(model.command_id == command_id, eligibility, model.expires_at > current_time)
            .with_for_update(skip_locked=True)
        ).one_or_none()
        return None if row is None else self._claim(row, claimed_by, current_time)

    def delete_completed_before(self, completed_before: datetime) -> int:
        rows = list(
            self._session.scalars(
                select(CodexCommandOutboxOrmModel)
                .where(
                    CodexCommandOutboxOrmModel.state == CodexCommandOutboxState.COMPLETED.value,
                    CodexCommandOutboxOrmModel.completed_at.is_not(None),
                    CodexCommandOutboxOrmModel.completed_at < completed_before,
                )
                .with_for_update(skip_locked=True)
            ).all()
        )
        for row in rows:
            self._session.delete(row)
        self._session.flush()
        return len(rows)

    def _to_orm(self, snapshot: CodexCommandOutboxSnapshot) -> CodexCommandOutboxOrmModel:
        return CodexCommandOutboxOrmModel(
            outbox_id=snapshot.outbox_id,
            operation_id=snapshot.operation_id,
            command_id=snapshot.command_id,
            host_id=snapshot.host_id,
            owner_subject_id=snapshot.owner_subject_id,
            cipher_algorithm=snapshot.payload.algorithm.value,
            cipher_key_id=snapshot.payload.key_id,
            cipher_nonce=snapshot.payload.nonce,
            ciphertext=snapshot.payload.ciphertext,
            aad_digest=snapshot.payload.aad_digest,
            state=snapshot.state.value,
            route_epoch=snapshot.route_epoch,
            dispatch_attempt=snapshot.dispatch_attempt,
            available_at=snapshot.available_at,
            expires_at=snapshot.expires_at,
            claimed_by=snapshot.claimed_by,
            claimed_at=snapshot.claimed_at,
            accepted_at=snapshot.accepted_at,
            completed_at=snapshot.completed_at,
            last_error_code=snapshot.last_error_code,
            created_at=snapshot.created_at,
            updated_at=snapshot.updated_at,
            version=snapshot.version,
        )

    def _to_snapshot(self, row: CodexCommandOutboxOrmModel) -> CodexCommandOutboxSnapshot:
        return CodexCommandOutboxSnapshot(
            outbox_id=row.outbox_id,
            operation_id=row.operation_id,
            command_id=row.command_id,
            host_id=row.host_id,
            owner_subject_id=row.owner_subject_id,
            payload=AeadEnvelope(
                algorithm=AeadAlgorithm(row.cipher_algorithm),
                key_id=row.cipher_key_id,
                nonce=row.cipher_nonce,
                ciphertext=row.ciphertext,
                aad_digest=row.aad_digest,
            ),
            state=CodexCommandOutboxState(row.state),
            route_epoch=row.route_epoch,
            dispatch_attempt=row.dispatch_attempt,
            available_at=CodexRepositoryDatetimeConverter.normalize_required(row.available_at),
            expires_at=CodexRepositoryDatetimeConverter.normalize_required(row.expires_at),
            claimed_by=row.claimed_by,
            claimed_at=CodexRepositoryDatetimeConverter.normalize_optional(row.claimed_at),
            accepted_at=CodexRepositoryDatetimeConverter.normalize_optional(row.accepted_at),
            completed_at=CodexRepositoryDatetimeConverter.normalize_optional(row.completed_at),
            last_error_code=row.last_error_code,
            created_at=CodexRepositoryDatetimeConverter.normalize_required(row.created_at),
            updated_at=CodexRepositoryDatetimeConverter.normalize_required(row.updated_at),
            version=row.version,
        )


class CodexApprovalRepositoryImpl(CodexApprovalRepositoryPort):
    """Codex 审批审计仓储实现。"""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_by_owner(self, owner_subject_id: str) -> list[CodexApprovalAuditSnapshot]:
        statement = (
            select(CodexApprovalAuditOrmModel)
            .join(
                CodexHostOrmModel,
                CodexHostOrmModel.host_id == CodexApprovalAuditOrmModel.host_id,
            )
            .where(
                CodexApprovalAuditOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.owner_subject_id == owner_subject_id,
                CodexHostOrmModel.revoked_at.is_(None),
            )
            .order_by(CodexApprovalAuditOrmModel.created_at.desc())
        )
        return [self._to_snapshot(row) for row in self._session.scalars(statement).all()]

    def get_by_id_and_owner(
        self,
        approval_id: UUID,
        owner_subject_id: str,
        *,
        for_update: bool = False,
    ) -> CodexApprovalAuditSnapshot | None:
        statement = select(CodexApprovalAuditOrmModel).where(
            CodexApprovalAuditOrmModel.approval_id == approval_id,
            CodexApprovalAuditOrmModel.owner_subject_id == owner_subject_id,
        )
        if for_update:
            statement = statement.with_for_update()
        row = self._session.scalars(statement).one_or_none()
        return None if row is None else self._to_snapshot(row)

    def add(self, snapshot: CodexApprovalAuditSnapshot) -> None:
        payload = snapshot.model_dump(exclude={"created_at", "updated_at"})
        self._session.add(
            CodexApprovalAuditOrmModel(
                **payload,
                created_at=snapshot.created_at,
                updated_at=snapshot.updated_at,
            )
        )

    def save(self, snapshot: CodexApprovalAuditSnapshot) -> None:
        """更新审批交付终态。"""

        self._session.merge(CodexApprovalAuditOrmModel(**snapshot.model_dump()))

    def claim_decision(
        self,
        *,
        approval_id: UUID,
        owner_subject_id: str,
        expected_version: int,
        decided_by: str,
        decision: str,
        decided_at: datetime,
    ) -> CodexApprovalAuditSnapshot | None:
        """通过版本与 pending 状态 CAS 保证多设备只有一次生效。"""

        statement = (
            update(CodexApprovalAuditOrmModel)
            .where(
                CodexApprovalAuditOrmModel.approval_id == approval_id,
                CodexApprovalAuditOrmModel.owner_subject_id == owner_subject_id,
                CodexApprovalAuditOrmModel.state == "pending",
                CodexApprovalAuditOrmModel.version == expected_version,
                or_(
                    CodexApprovalAuditOrmModel.expires_at.is_(None),
                    CodexApprovalAuditOrmModel.expires_at > decided_at,
                ),
            )
            .values(
                state="claimed",
                version=expected_version,
                decided_by=decided_by,
                decision=decision,
                decided_at=decided_at,
                updated_at=decided_at,
            )
        )
        result = self._session.execute(statement)
        row_count = cast(int, getattr(result, "rowcount", 0))
        if row_count != 1:
            return None
        return self.get_by_id_and_owner(approval_id, owner_subject_id)

    def _to_snapshot(self, row: CodexApprovalAuditOrmModel) -> CodexApprovalAuditSnapshot:
        return CodexApprovalAuditSnapshot.model_validate(
            {
                "approval_id": row.approval_id,
                "owner_subject_id": row.owner_subject_id,
                "host_id": row.host_id,
                "workspace_id": row.workspace_id,
                "thread_id": row.thread_id,
                "turn_id": row.turn_id,
                "item_id": row.item_id,
                "approval_kind": row.approval_kind,
                "risk_level": row.risk_level,
                "payload_digest": row.payload_digest,
                "display_summary": row.display_summary,
                "state": row.state,
                "version": row.version,
                "expires_at": CodexRepositoryDatetimeConverter.normalize_optional(row.expires_at),
                "decided_by": row.decided_by,
                "decision": row.decision,
                "decided_at": CodexRepositoryDatetimeConverter.normalize_optional(row.decided_at),
                "applied_at": CodexRepositoryDatetimeConverter.normalize_optional(row.applied_at),
                "created_at": CodexRepositoryDatetimeConverter.normalize_required(row.created_at),
                "updated_at": CodexRepositoryDatetimeConverter.normalize_required(row.updated_at),
            }
        )
