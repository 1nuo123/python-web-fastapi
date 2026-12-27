"""
任务执行 Outbox 仓储实现模块。
"""

from __future__ import annotations

from dataclasses import dataclass
from time import time

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, Select, and_, or_, select, update
from sqlalchemy.orm import Session

from src.core.persistence_contract.repository_contract import Repository
from src.infrastructure.persistence.orm_model.task_execution_outbox_orm_model import (
    TaskExecutionOutboxOrmModel,
    TaskExecutionOutboxStatus,
)

TASK_EXECUTION_OUTBOX_LIST_MIN_LIMIT = 1
TASK_EXECUTION_OUTBOX_LIST_MAX_LIMIT = 200
TASK_EXECUTION_OUTBOX_CLAIM_LEASE_SECONDS = 60


@dataclass(slots=True)
class TaskExecutionOutboxInsertResult:
    """
    任务执行 Outbox 写入结果。
    """

    record: TaskExecutionOutboxOrmModel


class TaskExecutionOutboxUpdatePayload(BaseModel):
    """
    任务执行 Outbox 更新载荷。
    """

    model_config = ConfigDict(extra="forbid")

    status: TaskExecutionOutboxStatus | None = None
    published_at_epoch: int | None = None
    failed_at_epoch: int | None = None
    failure_reason: str | None = None
    attempt_count: int | None = Field(default=None, ge=0)
    next_retry_at_epoch: int | None = None
    last_error_type: str | None = None
    last_error_message: str | None = None
    unknown_at_epoch: int | None = None
    claim_owner: str | None = None
    claimed_at_epoch: int | None = None


class TaskExecutionOutboxRepositoryImpl(Repository):
    """
    任务执行 Outbox 仓储实现。
    """

    def __init__(self, session: Session) -> None:
        """
        初始化任务执行 Outbox 仓储。
        """

        self._session = session

    def ping(self) -> bool:
        """
        探测任务执行 Outbox 仓储依赖是否可用。

        :returns: ``True`` 表示当前数据库会话可执行基础查询。
        :rtype: bool
        """

        self._session.execute(select(1))
        return True

    def insert(
        self,
        record: TaskExecutionOutboxOrmModel,
    ) -> TaskExecutionOutboxInsertResult:
        """
        写入任务执行 Outbox 记录。
        """

        self._session.add(record)
        self._session.flush()
        return TaskExecutionOutboxInsertResult(record=record)

    def get_by_message_id(self, message_id: str) -> TaskExecutionOutboxOrmModel | None:
        """
        按消息标识读取 Outbox 记录。
        """

        statement: Select[tuple[TaskExecutionOutboxOrmModel]] = select(
            TaskExecutionOutboxOrmModel
        ).where(TaskExecutionOutboxOrmModel.message_id == message_id)
        return self._session.execute(statement).scalar_one_or_none()

    @staticmethod
    def _due(now_epoch: int, lease_seconds: int) -> ColumnElement[bool]:
        model = TaskExecutionOutboxOrmModel
        return and_(
            model.status.in_(
                (TaskExecutionOutboxStatus.RESERVED, TaskExecutionOutboxStatus.RETRYING)
            ),
            or_(model.next_retry_at_epoch.is_(None), model.next_retry_at_epoch <= now_epoch),
            or_(model.claim_owner.is_(None), model.claimed_at_epoch <= now_epoch - lease_seconds),
        )

    def _candidates(
        self,
        now_epoch: int,
        lease_seconds: int,
        limit: int,
        created_before_epoch: int | None,
    ) -> Select[tuple[TaskExecutionOutboxOrmModel]]:
        model = TaskExecutionOutboxOrmModel
        statement = select(model).where(self._due(now_epoch, lease_seconds))
        if created_before_epoch is not None:
            statement = statement.where(
                or_(
                    model.status != TaskExecutionOutboxStatus.RESERVED,
                    model.created_at_epoch <= created_before_epoch,
                )
            )
        return statement.order_by(model.created_at_epoch, model.message_id).limit(
            self._normalize_limit(limit)
        )

    def list_reserved(
        self,
        *,
        limit: int,
        created_before_epoch: int | None = None,
    ) -> list[TaskExecutionOutboxOrmModel]:
        return list(
            self._session.scalars(
                self._candidates(
                    int(time()),
                    TASK_EXECUTION_OUTBOX_CLAIM_LEASE_SECONDS,
                    limit,
                    created_before_epoch,
                )
            )
        )

    def claim_due_records(
        self,
        now_epoch: int,
        lease_seconds: int,
        claim_token: str,
        limit: int,
        *,
        created_before_epoch: int | None = None,
    ) -> list[TaskExecutionOutboxOrmModel]:
        model = TaskExecutionOutboxOrmModel
        candidates = self._candidates(
            now_epoch, lease_seconds, limit, created_before_epoch
        ).with_only_columns(model.message_id)
        if self._session.get_bind().dialect.name == "postgresql":
            candidates = candidates.with_for_update(skip_locked=True)
        records = self._claim(
            model.message_id.in_(candidates), now_epoch, lease_seconds, claim_token
        )
        return sorted(records, key=lambda row: (row.created_at_epoch, row.message_id))

    def try_claim_record(
        self,
        task_id: str,
        now_epoch: int,
        lease_seconds: int,
        claim_token: str,
    ) -> TaskExecutionOutboxOrmModel | None:
        records = self._claim(
            TaskExecutionOutboxOrmModel.message_id == task_id, now_epoch, lease_seconds, claim_token
        )
        return records[0] if records else None

    def _claim(
        self,
        selector: ColumnElement[bool],
        now_epoch: int,
        lease_seconds: int,
        claim_token: str,
    ) -> list[TaskExecutionOutboxOrmModel]:
        if not claim_token or lease_seconds <= 0:
            raise ValueError("任务 Outbox 认领令牌和租期无效。")
        model = TaskExecutionOutboxOrmModel
        statement = (
            update(model)
            .where(selector, self._due(now_epoch, lease_seconds))
            .values(claim_owner=claim_token, claimed_at_epoch=now_epoch)
            .returning(model)
            .execution_options(synchronize_session=False, populate_existing=True)
        )
        return list(self._session.scalars(statement))

    def settle(
        self,
        message_id: str,
        patch: TaskExecutionOutboxUpdatePayload,
        *,
        claim_token: str | None,
    ) -> TaskExecutionOutboxOrmModel | None:
        """只有未知记录的人工恢复允许不携带租约。"""

        model = TaskExecutionOutboxOrmModel
        if not claim_token and patch.status is not TaskExecutionOutboxStatus.RETRYING:
            raise ValueError("任务 Outbox 结算需要认领令牌。")
        expected = (
            and_(
                model.claim_owner == claim_token,
                model.status.in_(
                    (TaskExecutionOutboxStatus.RESERVED, TaskExecutionOutboxStatus.RETRYING)
                ),
            )
            if claim_token
            else model.status == TaskExecutionOutboxStatus.UNKNOWN
        )
        values = patch.model_dump(mode="json", exclude_none=True)
        values.update(
            claim_owner=None,
            claimed_at_epoch=None,
            next_retry_at_epoch=patch.next_retry_at_epoch,
            unknown_at_epoch=patch.unknown_at_epoch,
        )
        return self._session.scalars(
            update(model)
            .where(model.message_id == message_id, expected)
            .values(**values)
            .returning(model)
            .execution_options(synchronize_session=False, populate_existing=True)
        ).one_or_none()

    def list_by_status(
        self,
        *,
        status: TaskExecutionOutboxStatus,
        limit: int,
    ) -> list[TaskExecutionOutboxOrmModel]:
        """按状态读取 Outbox 记录，用于诊断和受控恢复。"""

        effective_limit = self._normalize_limit(limit)
        statement: Select[tuple[TaskExecutionOutboxOrmModel]] = (
            select(TaskExecutionOutboxOrmModel)
            .where(TaskExecutionOutboxOrmModel.status == status.value)
            .order_by(
                TaskExecutionOutboxOrmModel.updated_at.asc(),
                TaskExecutionOutboxOrmModel.message_id.asc(),
            )
            .limit(effective_limit)
        )
        return list(self._session.execute(statement).scalars().all())

    def _normalize_limit(self, limit: int) -> int:
        """
        归一化列表限制。
        """

        if limit < TASK_EXECUTION_OUTBOX_LIST_MIN_LIMIT:
            return TASK_EXECUTION_OUTBOX_LIST_MIN_LIMIT
        return min(limit, TASK_EXECUTION_OUTBOX_LIST_MAX_LIMIT)
