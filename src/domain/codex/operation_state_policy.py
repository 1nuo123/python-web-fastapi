"""Codex 控制操作纯状态转换策略。"""

from src.domain.codex.host_status import CodexOperationStatus


class InvalidCodexOperationTransitionError(ValueError):
    """操作状态转换不满足冻结契约。"""


class CodexOperationStatePolicy:
    """校验操作状态只能沿允许边迁移。"""

    TERMINAL = frozenset(
        {
            CodexOperationStatus.COMPLETED,
            CodexOperationStatus.FAILED,
            CodexOperationStatus.CANCELLED,
        }
    )
    _allowed_targets: dict[CodexOperationStatus, frozenset[CodexOperationStatus]] = {
        CodexOperationStatus.PENDING: frozenset(
            {
                CodexOperationStatus.DISPATCHED,
                CodexOperationStatus.CANCELLED,
                CodexOperationStatus.FAILED,
            }
        ),
        CodexOperationStatus.DISPATCHED: frozenset(
            {
                CodexOperationStatus.ACKNOWLEDGED,
                CodexOperationStatus.TIMED_OUT,
                CodexOperationStatus.UNKNOWN,
                CodexOperationStatus.COMPLETED,
                CodexOperationStatus.FAILED,
            }
        ),
        CodexOperationStatus.ACKNOWLEDGED: frozenset(
            {
                CodexOperationStatus.UNKNOWN,
                CodexOperationStatus.COMPLETED,
                CodexOperationStatus.FAILED,
            }
        ),
        CodexOperationStatus.UNKNOWN: frozenset(
            {CodexOperationStatus.COMPLETED, CodexOperationStatus.FAILED}
        ),
        CodexOperationStatus.TIMED_OUT: frozenset(
            {
                CodexOperationStatus.UNKNOWN,
                CodexOperationStatus.ACKNOWLEDGED,
                CodexOperationStatus.COMPLETED,
                CodexOperationStatus.FAILED,
            }
        ),
        CodexOperationStatus.COMPLETED: frozenset(),
        CodexOperationStatus.FAILED: frozenset(),
        CodexOperationStatus.CANCELLED: frozenset(),
    }

    @classmethod
    def allowed_sources(
        cls, target: CodexOperationStatus, *, authoritative: bool
    ) -> frozenset[str]:
        """仅有权威结果或经核实的快照可以解除 unknown。"""

        return frozenset(
            source.value
            for source, targets in cls._allowed_targets.items()
            if target in targets and (authoritative or source is not CodexOperationStatus.UNKNOWN)
        )

    @staticmethod
    def ack_status(state: str) -> CodexOperationStatus | None:
        if state in {"received", "executing", "accepted", "completed"}:
            return CodexOperationStatus.ACKNOWLEDGED
        if state == "failed":
            return CodexOperationStatus.FAILED
        if state == "unknown":
            return CodexOperationStatus.UNKNOWN
        return None

    def validate_transition(
        self,
        current: CodexOperationStatus,
        target: CodexOperationStatus,
    ) -> None:
        """验证状态迁移，不执行持久化副作用。"""

        if target not in self._allowed_targets[current]:
            raise InvalidCodexOperationTransitionError(
                f"Codex 操作状态不允许从 {current.value} 转为 {target.value}。"
            )
