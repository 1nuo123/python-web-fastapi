"""在调用者事务中按 operation、outbox 顺序结算同一命令。"""

from __future__ import annotations

from datetime import datetime

from src.application.ports.codex_control_port import CodexControlPort
from src.core.codex_contract.command_outbox_contract import (
    CodexCommandOutboxSnapshot,
    CodexCommandOutboxState,
)
from src.core.codex_contract.operation_contract import CodexControlOperationSnapshot
from src.core.persistence_contract.unit_of_work_contract import PersistenceSession
from src.domain.codex.host_status import CodexOperationStatus
from src.domain.codex.operation_state_policy import CodexOperationStatePolicy

_OUTBOX_STATES = {
    CodexOperationStatus.ACKNOWLEDGED: CodexCommandOutboxState.ACCEPTED,
    CodexOperationStatus.UNKNOWN: CodexCommandOutboxState.UNKNOWN,
    CodexOperationStatus.COMPLETED: CodexCommandOutboxState.COMPLETED,
    CodexOperationStatus.CANCELLED: CodexCommandOutboxState.FAILED,
    CodexOperationStatus.FAILED: CodexCommandOutboxState.FAILED,
}


def settle_operation(
    control: CodexControlPort,
    session: PersistenceSession,
    operation: CodexControlOperationSnapshot,
    target: CodexOperationStatus,
    now: datetime,
    *,
    authoritative: bool = False,
    error_code: str | None = None,
    result_digest: str | None = None,
    claimed: CodexCommandOutboxSnapshot | None = None,
    route_epoch: int | None = None,
) -> CodexControlOperationSnapshot | None:
    """认领失效时返回 None，调用者须回滚。其他冲突返回数据库中胜出的状态。"""

    operations = control.create_codex_operation_repository(session)
    current = operations.save(
        operation.model_copy(
            update={
                "status": target.value,
                "error_code": error_code,
                "result_digest": result_digest,
                "accepted_at": now
                if target is CodexOperationStatus.ACKNOWLEDGED
                else operation.accepted_at,
                "completed_at": now if target in CodexOperationStatePolicy.TERMINAL else None,
                "updated_at": now,
            }
        ),
        authoritative=authoritative,
    )
    state = _OUTBOX_STATES.get(target)
    if current.status != target or state is None:
        return current
    # 重复进度回执不能撤销重启快照为 received 安排的同命令恢复投递。
    if (
        claimed is None
        and target is CodexOperationStatus.ACKNOWLEDGED
        and operation.status == target
    ):
        return current
    outbox = control.create_codex_command_outbox_repository(session)
    record = claimed or outbox.get_by_command_id(current.command_id, for_update=True)
    if record is None or record.state == state:
        return current
    saved = outbox.save(
        record.model_copy(
            update={
                "state": state,
                "accepted_at": record.accepted_at or current.accepted_at,
                "completed_at": current.completed_at,
                "last_error_code": current.error_code,
                "route_epoch": route_epoch if route_epoch is not None else record.route_epoch,
                "updated_at": now,
            }
        ),
        expected_version=record.version,
        expected_claimer=claimed.claimed_by if claimed else None,
    )
    if not saved:
        if claimed is not None:
            return None
        # 已锁定 outbox 后仍无法提交说明出现矛盾终态，禁止单边提交。
        raise RuntimeError("Codex操作与发件箱终态不一致。")
    return current
