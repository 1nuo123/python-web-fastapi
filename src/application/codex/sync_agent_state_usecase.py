"""Agent hello、心跳与 snapshot 的控制面索引同步用例。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import cast
from uuid import UUID, uuid4

from pydantic import JsonValue

from src.application.codex.operation_projection_service import (
    CodexAppliedOperationProjection,
    CodexOperationProjectionService,
)
from src.application.codex.operation_settlement import settle_operation
from src.application.ports.codex_control_port import CodexControlPort
from src.core.codex_contract.agent_device_auth_contract import AgentDevicePrincipal
from src.core.codex_contract.agent_protocol_contract import (
    AgentConversationSnapshotDetail,
    CodexAgentApprovalOpened,
    CodexAgentCommandAck,
    CodexAgentCommandResult,
    CodexAgentHeartbeat,
    CodexAgentHello,
    CodexAgentRealtimeEvent,
    CodexAgentStateSnapshot,
    CodexAgentWorkspaceSnapshot,
)
from src.core.codex_contract.agent_protocol_v2_contract import (
    AgentApprovalOpenedEventDetail,
    AgentApprovalResolvedEventDetail,
    AgentItemChangedEventDetail,
    AgentThreadChangedEventDetail,
    AgentThreadMetadataChangedEventDetail,
    AgentTurnChangedEventDetail,
)
from src.core.codex_contract.agent_runtime_health_contract import AgentRuntimeStatus
from src.core.codex_contract.app_server_schema_manifest_contract import (
    AppServerCapabilityCode,
    AppServerCapabilityDetail,
    AppServerNotificationName,
)
from src.core.codex_contract.app_server_used_contract import CodexCommandAuthorization
from src.core.codex_contract.approval_contract import (
    CodexApprovalAuditSnapshot,
    CodexApprovalState,
)
from src.core.codex_contract.command_outbox_contract import CodexCommandOutboxState
from src.core.codex_contract.host_contract import (
    CodexApprovalPolicy,
    CodexHostCapabilities,
    CodexHostCompatibilityDetail,
    CodexHostCompatibilityObservationDetail,
    CodexHostCompatibilityState,
    CodexHostDisconnectObservationDetail,
    CodexHostDoctorDetail,
    CodexHostDoctorState,
    CodexHostHeartbeatObservationDetail,
    CodexHostHelloObservationDetail,
    CodexHostObservation,
    CodexHostObservationHeader,
    CodexHostObservationType,
    CodexHostSnapshot,
    CodexHostUpdateDetail,
    CodexHostUpdateState,
    CodexSandboxMode,
)
from src.core.codex_contract.model_catalog_contract import CodexModelCatalog
from src.core.codex_contract.operation_contract import CodexControlOperationSnapshot
from src.core.codex_contract.product_command_contract import CodexProductCommandCode
from src.core.codex_contract.thread_contract import (
    CodexActiveTurnUpdateMode,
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
from src.core.persistence_contract.unit_of_work_contract import PersistenceSession
from src.core.worktree_contract.worktree_contract import GitWorktreePolicy
from src.domain.codex.host_status import CodexOperationStatus
from src.domain.codex.operation_state_policy import CodexOperationStatePolicy
from src.domain.codex.thread_execution_state import thread_status_for_phase
from src.domain.codex.thread_title_policy import CodexThreadTitlePolicy


class SyncCodexAgentStateUsecase:
    """仅同步控制元数据，不保存 prompt、Diff 或终端正文。"""

    def __init__(self, control_port: CodexControlPort, *, max_workspaces_per_host: int) -> None:
        self._control_port = control_port
        self._max_workspaces_per_host = max_workspaces_per_host
        self._projection_service = CodexOperationProjectionService(control_port)

    def accept_hello(
        self,
        hello: CodexAgentHello,
        principal: AgentDevicePrincipal,
        *,
        observed_at: datetime | None = None,
    ) -> None:
        """把设备认证后的 hello 写入所属主机。"""

        unit_of_work = self._control_port.create_unit_of_work()
        try:
            repository = self._control_port.create_codex_host_repository(unit_of_work.get_session())
            runtime = AgentRuntimeStatus.model_validate(
                hello.capabilities.get("runtime_status") or {}
            )
            doctor_state = {
                "pass": CodexHostDoctorState.HEALTHY,
                "warn": CodexHostDoctorState.DEGRADED,
                "failed": CodexHostDoctorState.DEGRADED,
                "blocked": CodexHostDoctorState.BLOCKED,
            }.get(runtime.doctor_state or "", CodexHostDoctorState.UNKNOWN)
            update_state = {
                "current": CodexHostUpdateState.CURRENT,
                "updated": CodexHostUpdateState.CURRENT,
                "rolled_back": CodexHostUpdateState.FAILED,
                "failed": CodexHostUpdateState.FAILED,
                "blocked": CodexHostUpdateState.FAILED,
            }.get(runtime.update_state or "", CodexHostUpdateState.UNKNOWN)
            observation = CodexHostObservation(
                header=CodexHostObservationHeader(
                    detail_kind=CodexHostObservationType.HELLO,
                    host_id=hello.host_id,
                    owner_subject_id=principal.owner_subject_id,
                    observed_at=observed_at or datetime.now(UTC),
                ),
                detail=CodexHostHelloObservationDetail(
                    agent_version=hello.agent_version,
                    codex_version=hello.codex_version,
                    agent_protocol_version=hello.agent_protocol_version,
                    app_server_schema_digest=hello.app_server_schema_digest,
                    capabilities=self._map_host_capabilities(hello),
                    doctor=CodexHostDoctorDetail(
                        state=doctor_state,
                        checked_at=runtime.doctor_checked_at,
                        issue_codes=runtime.doctor_issue_codes,
                    ),
                    update=CodexHostUpdateDetail(
                        state=update_state,
                        current_version=hello.agent_version,
                        target_version=runtime.update_target_version,
                        last_checked_at=runtime.update_checked_at,
                        last_result=runtime.update_reason_code or runtime.update_state,
                    ),
                ),
            )
            previous = repository.get_by_id_and_owner(hello.host_id, principal.owner_subject_id)
            new_instance = hello.capabilities.get("app_server_instance_id")
            if (
                previous is not None
                and previous.capabilities.app_server_instance_id
                and new_instance != previous.capabilities.app_server_instance_id
            ):
                approvals = self._control_port.create_codex_approval_repository(
                    unit_of_work.get_session()
                )
                for approval in approvals.list_by_owner(principal.owner_subject_id):
                    if approval.host_id == hello.host_id and approval.state in {
                        CodexApprovalState.PENDING,
                        CodexApprovalState.CLAIMED,
                        CodexApprovalState.DELIVERY_FAILED,
                    }:
                        approvals.save(
                            approval.model_copy(
                                update={
                                    "state": CodexApprovalState.EXPIRED,
                                    "updated_at": datetime.now(UTC),
                                }
                            )
                        )
            if repository.apply_observation(observation) is None:
                raise PermissionError("Agent凭据绑定的主机不存在。")
            unit_of_work.commit()
        except BaseException:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def _map_host_capabilities(self, hello: CodexAgentHello) -> CodexHostCapabilities:
        typed_items = hello.capabilities.get("items")
        if isinstance(typed_items, list):
            items: list[AppServerCapabilityDetail] = []
            for item in typed_items:
                try:
                    items.append(AppServerCapabilityDetail.model_validate(item))
                except ValueError:
                    continue
            return CodexHostCapabilities(
                items=tuple(items),
                model_catalog=CodexModelCatalog.model_validate(
                    hello.capabilities.get("model_catalog") or {}
                ),
                app_server_instance_id=(
                    value
                    if isinstance(value := hello.capabilities.get("app_server_instance_id"), str)
                    else None
                ),
                model_ids=self._read_capability_strings(hello, "model_ids"),
                reasoning_efforts=self._read_capability_strings(
                    hello,
                    "reasoning_efforts",
                ),
                sandbox_modes=tuple(
                    CodexSandboxMode(value)
                    for value in self._read_capability_strings(hello, "sandbox_modes")
                ),
                approval_policies=tuple(
                    CodexApprovalPolicy(value)
                    for value in self._read_capability_strings(
                        hello,
                        "approval_policies",
                    )
                ),
            )
        items = []
        for group_name in ("thread", "turn"):
            values = hello.capabilities.get(group_name)
            if not isinstance(values, list):
                continue
            for value in values:
                if not isinstance(value, str):
                    continue
                try:
                    code = AppServerCapabilityCode(f"{group_name}.{value}")
                except ValueError:
                    continue
                items.append(AppServerCapabilityDetail(code=code, version=1))
        return CodexHostCapabilities(items=tuple(items))

    def _read_capability_strings(
        self,
        hello: CodexAgentHello,
        field_name: str,
    ) -> tuple[str, ...]:
        values = hello.capabilities.get(field_name)
        if not isinstance(values, list):
            return ()
        return tuple(value for value in values if isinstance(value, str) and value)

    def accept_compatibility(
        self,
        host_id: UUID,
        principal: AgentDevicePrincipal,
        compatibility: CodexCommandAuthorization,
    ) -> None:
        """持久化已协商的兼容状态，DB 仍只保存最后已知值。"""

        unit_of_work = self._control_port.create_unit_of_work()
        try:
            repository = self._control_port.create_codex_host_repository(unit_of_work.get_session())
            observation = CodexHostObservation(
                header=CodexHostObservationHeader(
                    detail_kind=CodexHostObservationType.COMPATIBILITY,
                    host_id=host_id,
                    owner_subject_id=principal.owner_subject_id,
                    observed_at=datetime.now(UTC),
                ),
                detail=CodexHostCompatibilityObservationDetail(
                    compatibility=CodexHostCompatibilityDetail(
                        state=CodexHostCompatibilityState(compatibility.state.value),
                        reason_code=compatibility.reasons[0] if compatibility.reasons else None,
                        allowed_commands=tuple(sorted(compatibility.allowed_commands)),
                        degradation_reasons=compatibility.reasons,
                    )
                ),
            )
            if repository.apply_observation(observation) is None:
                raise PermissionError("Agent兼容性主机不存在。")
            unit_of_work.commit()
        except BaseException:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def accept_heartbeat(
        self,
        heartbeat: CodexAgentHeartbeat,
        principal: AgentDevicePrincipal,
        *,
        observed_at: datetime | None = None,
    ) -> None:
        """刷新当前所有者主机的在线时间。"""

        unit_of_work = self._control_port.create_unit_of_work()
        try:
            repository = self._control_port.create_codex_host_repository(unit_of_work.get_session())
            observation = CodexHostObservation(
                header=CodexHostObservationHeader(
                    detail_kind=CodexHostObservationType.HEARTBEAT,
                    host_id=heartbeat.host_id,
                    owner_subject_id=principal.owner_subject_id,
                    observed_at=observed_at or datetime.now(UTC),
                ),
                detail=CodexHostHeartbeatObservationDetail(
                    app_server_instance_id=heartbeat.app_server_instance_id,
                ),
            )
            if repository.apply_observation(observation) is None:
                raise PermissionError("Agent心跳主机不存在。")
            unit_of_work.commit()
        except BaseException:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def accept_disconnect(
        self,
        host_id: UUID,
        principal: AgentDevicePrincipal,
        connection_started_at: datetime,
    ) -> CodexHostSnapshot | None:
        """仅在当前权威连接消失后把所属主机标记离线。"""

        unit_of_work = self._control_port.create_unit_of_work()
        try:
            repository = self._control_port.create_codex_host_repository(unit_of_work.get_session())
            observation = CodexHostObservation(
                header=CodexHostObservationHeader(
                    detail_kind=CodexHostObservationType.DISCONNECT,
                    host_id=host_id,
                    owner_subject_id=principal.owner_subject_id,
                    observed_at=datetime.now(UTC),
                ),
                detail=CodexHostDisconnectObservationDetail(
                    connection_started_at=connection_started_at,
                ),
            )
            host = repository.apply_observation(observation)
            unit_of_work.commit()
            return host
        except BaseException:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def accept_snapshot(
        self,
        snapshot: CodexAgentStateSnapshot,
        principal: AgentDevicePrincipal,
    ) -> None:
        """按 host 所有权 upsert 工作区与线程索引。"""

        unit_of_work = self._control_port.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            host_repository = self._control_port.create_codex_host_repository(session)
            if (
                host_repository.get_by_id_and_owner(
                    snapshot.host_id,
                    principal.owner_subject_id,
                )
                is None
            ):
                raise PermissionError("Agent快照主机不存在。")
            workspace_repository = self._control_port.create_codex_workspace_repository(session)
            thread_repository = self._control_port.create_codex_thread_repository(session)
            registered_workspaces = workspace_repository.list_by_host_and_owner(
                snapshot.host_id,
                principal.owner_subject_id,
                include_disabled=True,
            )
            reported_workspace_keys = {workspace.key for workspace in snapshot.workspaces}
            workspace_ids: dict[str, UUID] = {}
            for workspace in snapshot.workspaces:
                existing = workspace_repository.get_by_agent_key_and_owner(
                    snapshot.host_id,
                    workspace.key,
                    principal.owner_subject_id,
                )
                # 删除是身份的终态；恢复旧配置不能让旧会话执行到重新登记的目录。
                if existing is not None and existing.retired_at is not None:
                    continue
                workspace_state = self._build_workspace_snapshot(
                    host_id=snapshot.host_id,
                    owner_subject_id=principal.owner_subject_id,
                    captured_at=snapshot.captured_at,
                    workspace=workspace,
                    existing=existing,
                )
                workspace_ids[workspace.key] = workspace_state.workspace_id
                if existing is None:
                    if (
                        workspace_repository.count_enabled_by_host_and_owner(
                            snapshot.host_id,
                            principal.owner_subject_id,
                        )
                        >= self._max_workspaces_per_host
                    ):
                        raise PermissionError("Codex主机登记的工作区数量已经达到配额上限。")
                    workspace_repository.add(workspace_state)
                else:
                    workspace_repository.save(workspace_state)
            for registered_workspace in registered_workspaces:
                if (
                    registered_workspace.retired_at is not None
                    or registered_workspace.agent_workspace_key in reported_workspace_keys
                ):
                    continue
                workspace_repository.save(
                    registered_workspace.model_copy(
                        update={
                            "enabled": False,
                            "retired_at": snapshot.captured_at,
                            "updated_at": snapshot.captured_at,
                            "version": registered_workspace.version + 1,
                        }
                    )
                )
            # Make newly discovered workspace rows visible to the thread foreign key
            # before SQLAlchemy batches the thread index inserts.
            unit_of_work.flush()
            for raw_thread in snapshot.threads:
                workspace_key = raw_thread.workspace_key
                if workspace_key not in workspace_ids:
                    continue
                thread_id = raw_thread.thread_id
                existing_thread = thread_repository.get_by_upstream_id_and_owner(
                    snapshot.host_id,
                    thread_id,
                    principal.owner_subject_id,
                )
                thread_state = self._build_thread_snapshot(
                    raw_thread=raw_thread,
                    host_id=snapshot.host_id,
                    workspace_id=workspace_ids[workspace_key],
                    owner_subject_id=principal.owner_subject_id,
                    captured_at=snapshot.captured_at,
                    existing=existing_thread,
                )
                if existing_thread is None:
                    thread_repository.add(thread_state)
                else:
                    thread_repository.save(thread_state)
            unit_of_work.flush()
            self._reconcile_operations(
                session=session,
                snapshot=snapshot,
                owner_subject_id=principal.owner_subject_id,
            )
            unit_of_work.commit()
        except BaseException:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def accept_command_ack(
        self,
        ack: CodexAgentCommandAck,
        principal: AgentDevicePrincipal,
    ) -> CodexAppliedOperationProjection | None:
        """收敛 HTTP 超时后迟到或重连回放的 Agent ack。"""

        status = CodexOperationStatePolicy.ack_status(ack.state)
        if status is None:
            return None
        return self._update_operation(
            operation_id=ack.operation_id,
            command_id=ack.command_id,
            principal=principal,
            status=status,
        )

    def accept_command_result(
        self,
        result: CodexAgentCommandResult,
        principal: AgentDevicePrincipal,
    ) -> CodexAppliedOperationProjection | None:
        """把 Agent 最终结果收敛到 operation，正文只计算摘要不落库。"""

        result_digest = hashlib.sha256(
            json.dumps(
                result.result,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return self._update_operation(
            operation_id=result.operation_id,
            command_id=result.command_id,
            principal=principal,
            status=CodexOperationStatus(result.outcome),
            result=result,
            result_digest=result_digest if result.outcome != "unknown" else None,
        )

    def _ensure_started_thread_index(
        self,
        session: PersistenceSession,
        operation: CodexControlOperationSnapshot,
        thread_id: str,
        now: datetime,
    ) -> CodexControlOperationSnapshot:
        """结果帧和恢复摘要共用同一事务内身份物化；completed 必须意味着可读取。"""
        repository = self._control_port.create_codex_thread_repository(session)
        if operation.workspace_id is None:
            raise ValueError("新会话缺少项目归属。")
        if (
            repository.get_by_upstream_id_and_owner(
                operation.host_id, thread_id, operation.owner_subject_id
            )
            is None
        ):
            title = CodexThreadTitlePolicy().resolve(created_at=now)
            repository.add(
                CodexThreadIndexSnapshot(
                    thread_index_id=uuid4(),
                    host_id=operation.host_id,
                    workspace_id=operation.workspace_id,
                    owner_subject_id=operation.owner_subject_id,
                    upstream_thread_id=thread_id,
                    display_name=title.display_name,
                    title_source=title.source,
                    model=None,
                    model_provider=None,
                    reasoning_effort=None,
                    status=CodexThreadStatus.IDLE,
                    active_turn_id=None,
                    archived=False,
                    is_pinned=False,
                    source_kind="remote",
                    created_at=now,
                    recency_at=now,
                    updated_at=now,
                    last_synced_at=now,
                )
            )
        return operation.model_copy(update={"thread_id": thread_id})

    def _read_result_thread_id(self, result: JsonValue | None) -> str | None:
        if not isinstance(result, Mapping):
            return None
        thread = result.get("thread")
        if isinstance(thread, Mapping):
            value = thread.get("id")
            if isinstance(value, str) and value:
                return value
        value = result.get("threadId") or result.get("upstreamThreadId")
        return value if isinstance(value, str) and value else None

    def _apply_completed_thread_command(
        self,
        session: PersistenceSession,
        operation: CodexControlOperationSnapshot,
        now: datetime,
    ) -> None:
        if operation.thread_id is None:
            return
        if operation.operation_type == "thread.start":
            self._ensure_started_thread_index(session, operation, operation.thread_id, now)
            return
        if operation.operation_type not in {
            CodexProductCommandCode.THREAD_ARCHIVE.value,
            CodexProductCommandCode.THREAD_UNARCHIVE.value,
        }:
            return
        repository = self._control_port.create_codex_thread_repository(session)
        thread = repository.get_by_upstream_id_and_owner(
            operation.host_id, operation.thread_id, operation.owner_subject_id
        )
        if thread is None or thread.last_synced_at > now:
            return
        archived = operation.operation_type == CodexProductCommandCode.THREAD_ARCHIVE.value
        repository.save(
            thread.model_copy(
                update={"archived": archived, "updated_at": now, "last_synced_at": now}
            )
        )

    def accept_realtime_event(
        self,
        event: CodexAgentRealtimeEvent,
        principal: AgentDevicePrincipal,
    ) -> CodexThreadIndexSnapshot | None:
        """用 turn/thread 生命周期事件更新控制面并发事实，不保存正文。"""

        params = (
            cast(Mapping[str, JsonValue], event.params) if isinstance(event.params, Mapping) else {}
        )
        thread_id: str | None = None
        status: CodexThreadStatus | None = None
        active_turn_id: str | None = None
        active_turn_mode = CodexActiveTurnUpdateMode.PRESERVE
        display_name: str | None = None
        archived: bool | None = None
        activity_at: datetime | None = None
        detail = event.detail
        if isinstance(detail, AgentTurnChangedEventDetail):
            thread_id = detail.thread_id
            activity_at = event.occurred_at
            if detail.method is AppServerNotificationName.TURN_STARTED:
                status = CodexThreadStatus.ACTIVE
                active_turn_id = detail.turn_id
                active_turn_mode = CodexActiveTurnUpdateMode.SET
            else:
                status = self._read_thread_status(detail.status)
                active_turn_mode = CodexActiveTurnUpdateMode.CLEAR
        elif isinstance(detail, AgentThreadChangedEventDetail):
            thread_id = detail.thread.thread_id
            status = self._read_thread_status(detail.thread.status)
            display_name = detail.thread.display_name
            archived = detail.thread.archived
            if detail.thread.recency_at is not None:
                activity_at = datetime.fromtimestamp(detail.thread.recency_at, UTC)
        elif isinstance(detail, AgentThreadMetadataChangedEventDetail):
            thread_id = detail.thread_id
            display_name = detail.display_name
            archived = detail.archived
            if archived is not None:
                activity_at = event.occurred_at
        elif isinstance(detail, AgentItemChangedEventDetail):
            thread_id = detail.thread_id
            activity_at = event.occurred_at
        elif isinstance(detail, AgentApprovalOpenedEventDetail):
            thread_id = detail.approval.thread_id
            activity_at = event.occurred_at
        else:
            raw_thread_id = params.get("threadId")
            thread_id = raw_thread_id if isinstance(raw_thread_id, str) else None
        if thread_id is None:
            return None
        if detail is None and event.method == AppServerNotificationName.TURN_STARTED.value:
            turn = params.get("turn")
            if isinstance(turn, Mapping):
                turn_id = cast(Mapping[str, object], turn).get("id")
                active_turn_id = turn_id if isinstance(turn_id, str) else None
            status = CodexThreadStatus.ACTIVE
            active_turn_mode = CodexActiveTurnUpdateMode.SET
            activity_at = event.occurred_at
        elif detail is None and event.method == AppServerNotificationName.TURN_COMPLETED.value:
            turn = params.get("turn")
            turn_status = (
                cast(Mapping[str, object], turn).get("status")
                if isinstance(turn, Mapping)
                else None
            )
            status = self._read_thread_status(cast(JsonValue | None, turn_status))
            active_turn_mode = CodexActiveTurnUpdateMode.CLEAR
            activity_at = event.occurred_at
        elif (
            detail is None and event.method == AppServerNotificationName.THREAD_STATUS_CHANGED.value
        ):
            status = self._read_thread_status(params.get("status"))
            active_turn_mode = (
                CodexActiveTurnUpdateMode.PRESERVE
                if status is CodexThreadStatus.ACTIVE
                else CodexActiveTurnUpdateMode.CLEAR
            )
        elif detail is None and event.method == AppServerNotificationName.THREAD_NAME_UPDATED.value:
            raw_name = params.get("threadName")
            display_name = raw_name if isinstance(raw_name, str) and raw_name else None
        elif detail is None and event.method == AppServerNotificationName.THREAD_ARCHIVED.value:
            archived = True
            activity_at = event.occurred_at
        elif detail is None and event.method == AppServerNotificationName.THREAD_UNARCHIVED.value:
            archived = False
            activity_at = event.occurred_at
        display_name = CodexThreadTitlePolicy().normalize(display_name)
        execution_settings = (
            detail.execution_settings
            if isinstance(detail, AgentThreadMetadataChangedEventDetail)
            else None
        )
        if (
            status is None
            and display_name is None
            and archived is None
            and activity_at is None
            and execution_settings is None
        ):
            return None
        unit_of_work = self._control_port.create_unit_of_work()
        try:
            repository = self._control_port.create_codex_thread_repository(
                unit_of_work.get_session()
            )
            thread = repository.get_by_upstream_id_and_owner(
                event.host_id,
                thread_id,
                principal.owner_subject_id,
            )
            if thread is None:
                unit_of_work.commit()
                return None
            if thread.turn_runtime is not None and isinstance(
                detail, AgentThreadChangedEventDetail
            ):
                # Thread metadata has no turn identity or fencing information.
                status = thread_status_for_phase(thread.turn_runtime.phase)
                active_turn_mode = CodexActiveTurnUpdateMode.PRESERVE
                active_turn_id = None
            synchronized_at = datetime.now(UTC)
            if display_name is not None:
                title = CodexThreadTitlePolicy().resolve(
                    created_at=thread.created_at,
                    app_server_title=display_name,
                )
                thread = (
                    repository.promote_title(
                        host_id=event.host_id,
                        upstream_thread_id=thread_id,
                        owner_subject_id=principal.owner_subject_id,
                        display_name=title.display_name,
                        source=title.source,
                        updated_at=synchronized_at,
                    )
                    or thread
                )
            if activity_at is not None:
                thread = (
                    repository.advance_activity(
                        host_id=event.host_id,
                        upstream_thread_id=thread_id,
                        owner_subject_id=principal.owner_subject_id,
                        occurred_at=activity_at,
                    )
                    or thread
                )
            if status is not None or archived is not None or execution_settings is not None:
                thread = (
                    repository.apply_runtime_state(
                        host_id=event.host_id,
                        upstream_thread_id=thread_id,
                        owner_subject_id=principal.owner_subject_id,
                        state_update=CodexThreadRuntimeStateUpdate(
                            status=status,
                            active_turn_mode=active_turn_mode,
                            active_turn_id=active_turn_id,
                            archived=archived,
                            execution_settings=execution_settings,
                            synchronized_at=synchronized_at,
                        ),
                    )
                    or thread
                )
            unit_of_work.commit()
            return thread
        except BaseException:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def accept_realtime_events(
        self,
        events: tuple[CodexAgentRealtimeEvent, ...],
        principal: AgentDevicePrincipal,
    ) -> tuple[CodexThreadIndexSnapshot | None, ...]:
        """按 Agent 已验证顺序同步一批控制面事件，不在该层广播浏览器消息。"""

        return tuple(self.accept_realtime_event(event, principal) for event in events)

    def accept_approval_resolved(
        self,
        detail: AgentApprovalResolvedEventDetail,
        host_id: UUID,
        principal: AgentDevicePrincipal,
    ) -> CodexApprovalAuditSnapshot | None:
        unit_of_work = self._control_port.create_unit_of_work()
        try:
            repository = self._control_port.create_codex_approval_repository(
                unit_of_work.get_session()
            )
            approval = repository.get_by_id_and_owner(
                detail.approval_id, principal.owner_subject_id, for_update=True
            )
            if (
                approval is None
                or approval.host_id != host_id
                or approval.thread_id != detail.thread_id
                or approval.turn_id != detail.turn_id
            ):
                return None
            if approval.state in {
                CodexApprovalState.APPLIED,
                CodexApprovalState.CANCELLED,
                CodexApprovalState.EXPIRED,
            }:
                return approval
            now = datetime.now(UTC)
            applied = detail.reason == "resolved" and approval.decision is not None
            updated = approval.model_copy(
                update={
                    "state": CodexApprovalState.APPLIED
                    if applied
                    else CodexApprovalState.EXPIRED
                    if detail.reason == "expired"
                    else CodexApprovalState.CANCELLED,
                    "applied_at": now if applied else approval.applied_at,
                    "updated_at": now,
                }
            )
            repository.save(updated)
            unit_of_work.commit()
            return updated
        except BaseException:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def accept_approval_opened(
        self,
        approval: CodexAgentApprovalOpened,
        principal: AgentDevicePrincipal,
    ) -> None:
        """持久化脱敏审批摘要；命令、路径、代码与 Diff 永不落库。"""

        unit_of_work = self._control_port.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            thread_repository = self._control_port.create_codex_thread_repository(session)
            thread = thread_repository.get_by_upstream_id_and_owner(
                approval.host_id,
                approval.thread_id,
                principal.owner_subject_id,
            )
            if thread is None:
                raise PermissionError("Agent审批thread不属于设备所有者。")
            now = datetime.now(UTC)
            thread_repository.advance_activity(
                host_id=approval.host_id,
                upstream_thread_id=approval.thread_id,
                owner_subject_id=principal.owner_subject_id,
                occurred_at=now,
            )
            repository = self._control_port.create_codex_approval_repository(session)
            if (
                repository.get_by_id_and_owner(
                    approval.approval_id,
                    principal.owner_subject_id,
                    for_update=True,
                )
                is None
            ):
                repository.add(
                    CodexApprovalAuditSnapshot(
                        approval_id=approval.approval_id,
                        owner_subject_id=principal.owner_subject_id,
                        host_id=approval.host_id,
                        workspace_id=thread.workspace_id,
                        thread_id=approval.thread_id,
                        turn_id=approval.turn_id,
                        item_id=approval.item_id,
                        approval_kind=approval.approval_kind,
                        risk_level=approval.risk_level,
                        payload_digest=approval.payload_digest,
                        display_summary=approval.display_summary,
                        state=CodexApprovalState.PENDING,
                        version=approval.version,
                        expires_at=approval.expires_at,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                current = repository.get_by_id_and_owner(
                    approval.approval_id,
                    principal.owner_subject_id,
                    for_update=True,
                )
                if (
                    current is not None
                    and approval.version > current.version
                    and current.state
                    in {
                        CodexApprovalState.PENDING,
                        CodexApprovalState.CLAIMED,
                        CodexApprovalState.DELIVERY_FAILED,
                    }
                ):
                    repository.save(
                        current.model_copy(
                            update={
                                "payload_digest": approval.payload_digest,
                                "display_summary": approval.display_summary,
                                "version": approval.version,
                                "state": CodexApprovalState.PENDING,
                                "decided_by": None,
                                "decision": None,
                                "decided_at": None,
                                "applied_at": None,
                                "expires_at": approval.expires_at,
                                "updated_at": now,
                            }
                        )
                    )
            unit_of_work.commit()
        except BaseException:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def _update_operation(
        self,
        *,
        operation_id: UUID,
        command_id: UUID,
        principal: AgentDevicePrincipal,
        status: CodexOperationStatus,
        result: CodexAgentCommandResult | None = None,
        result_digest: str | None = None,
    ) -> CodexAppliedOperationProjection | None:
        unit_of_work = self._control_port.create_unit_of_work()
        try:
            session = unit_of_work.get_session()
            repository = self._control_port.create_codex_operation_repository(session)
            operation = repository.get_by_id_and_owner(operation_id, principal.owner_subject_id)
            if operation is None:
                # 瞬时只读命令不创建控制面 operation。
                return None
            if operation.command_id != command_id or str(operation.host_id) != principal.host_id:
                raise PermissionError("Agent回执与原操作身份不一致。")
            if (
                result is not None
                and operation.operation_type == "thread.start"
                and status is CodexOperationStatus.COMPLETED
            ):
                thread_id = self._read_result_thread_id(result.result)
                if not thread_id or operation.workspace_id is None:
                    status = CodexOperationStatus.UNKNOWN
                else:
                    operation = operation.model_copy(update={"thread_id": thread_id})
            now = datetime.now(UTC)
            updated = settle_operation(
                self._control_port,
                session,
                operation,
                status,
                now,
                authoritative=result is not None,
                result_digest=result_digest,
                error_code=result.error_code if result is not None else None,
            )
            projection = None
            if updated is not None and updated.status == status and operation.status != status:
                if status is CodexOperationStatus.COMPLETED and updated.completed_at == now:
                    self._apply_completed_thread_command(session, updated, now)
                if status in {CodexOperationStatus.ACKNOWLEDGED, CodexOperationStatus.COMPLETED}:
                    projection = self._projection_service.apply_accepted(
                        session=session, operation=updated
                    )
            unit_of_work.commit()
            return projection
        except BaseException:
            unit_of_work.rollback()
            raise
        finally:
            unit_of_work.dispose()

    def _reconcile_operations(
        self,
        *,
        session: PersistenceSession,
        snapshot: CodexAgentStateSnapshot,
        owner_subject_id: str,
    ) -> None:
        """只依据明确的账本或上游实证对账，分页缺项不能证明未执行。"""

        repository = self._control_port.create_codex_operation_repository(session)
        outbox = self._control_port.create_codex_command_outbox_repository(session)
        threads = self._control_port.create_codex_thread_repository(session)
        now = snapshot.captured_at
        for raw in snapshot.pending_commands:
            command_id = raw.get("command_id")
            if not isinstance(command_id, str) or not isinstance(raw.get("operation_id"), str):
                continue
            try:
                operation = repository.get_by_host_and_command_id(
                    snapshot.host_id, UUID(command_id)
                )
            except ValueError:
                continue
            if (
                operation is None
                or operation.owner_subject_id != owner_subject_id
                or raw.get("operation_id") != str(operation.operation_id)
                or raw.get("command_kind", raw.get("command_type")) != operation.operation_type
            ):
                continue
            state = raw.get("state")
            summary = raw.get("result_summary")
            thread_id = summary.get("upstream_thread_id") if isinstance(summary, dict) else None
            turn_id = summary.get("upstream_turn_id") if isinstance(summary, dict) else None
            outcome = summary.get("outcome_code") if isinstance(summary, dict) else None
            expired = operation.ack_deadline_at is not None and operation.ack_deadline_at <= now
            if state == "received" and outcome == "interrupted_before_execution":
                if operation.updated_at > now:
                    continue
                if expired:
                    state = "failed"
                elif operation.status in {
                    CodexOperationStatus.DISPATCHED,
                    CodexOperationStatus.ACKNOWLEDGED,
                    CodexOperationStatus.TIMED_OUT,
                }:
                    # 在收到 ACK 后掉电，旧 outbox 可能已停止扫描。仅唤醒同一条加密命令。
                    existing = outbox.get_by_command_id(operation.command_id, for_update=True)
                    if (
                        existing is not None
                        and existing.state is CodexCommandOutboxState.ACCEPTED
                        and existing.updated_at <= now
                        and existing.expires_at > now
                    ):
                        outbox.save(
                            existing.model_copy(
                                update={
                                    "state": CodexCommandOutboxState.DEFERRED,
                                    "available_at": now,
                                    "updated_at": now,
                                }
                            ),
                            expected_version=existing.version,
                        )
                    continue
            if state not in ("completed", "failed", "unknown"):
                continue
            if (
                operation.status not in CodexOperationStatePolicy.TERMINAL
                and operation.updated_at > now
            ):
                continue
            if isinstance(thread_id, str) and thread_id:
                if operation.thread_id and operation.thread_id != thread_id:
                    continue
                recovered = threads.get_by_upstream_id_and_owner(
                    operation.host_id, thread_id, owner_subject_id
                )
                if recovered is not None and recovered.workspace_id != operation.workspace_id:
                    continue
                if state == "unknown":
                    if (
                        operation.operation_type == "turn.start"
                        and isinstance(turn_id, str)
                        and turn_id
                    ):
                        if recovered is not None:
                            matches_runtime = recovered.active_turn_id == turn_id or (
                                recovered.turn_runtime is not None
                                and recovered.turn_runtime.turn_id == turn_id
                            )
                            if outcome == "upstream_turn_verified" or (
                                matches_runtime
                                and outcome not in {"execution_root_unverified", "upstream_turn_absent"}
                            ):
                                state = "completed"
                            elif outcome == "upstream_turn_absent" and expired and not matches_runtime:
                                state = "failed"
                    elif operation.operation_type == "thread.start":
                        if outcome == "upstream_thread_verified" or (
                            recovered is not None
                            and recovered.last_synced_at == now
                            and outcome != "execution_root_unverified"
                        ):
                            state = "completed"
                        elif recovered is None and outcome == "upstream_thread_absent" and expired:
                            state = "failed"
                    elif (
                        operation.operation_type in {"thread.archive", "thread.unarchive"}
                        and recovered is not None
                        and recovered.last_synced_at == now
                        and recovered.archived == (operation.operation_type == "thread.archive")
                    ):
                        state = "completed"
                if state == "completed" and operation.operation_type == "thread.start":
                    operation = operation.model_copy(update={"thread_id": thread_id})
            if (
                state == "completed"
                and operation.operation_type == "thread.start"
                and not operation.thread_id
            ):
                state = "unknown"
            target = CodexOperationStatus(str(state))
            if operation.status == target:
                continue
            if (
                operation.status in CodexOperationStatePolicy.TERMINAL
                and target not in CodexOperationStatePolicy.TERMINAL
            ):
                continue
            updated = settle_operation(
                self._control_port,
                session,
                operation,
                target,
                now,
                authoritative=True,
                error_code=(
                    "agent_reconciliation_required"
                    if state == "unknown"
                    else "agent_command_failed"
                    if state == "failed"
                    else None
                ),
            )
            if (
                updated is not None
                and operation.status != "completed"
                and updated.status == "completed"
                and updated.completed_at == now
            ):
                self._apply_completed_thread_command(session, updated, now)
                self._projection_service.apply_accepted(session=session, operation=updated)

    def _build_workspace_snapshot(
        self,
        *,
        host_id: UUID,
        owner_subject_id: str,
        captured_at: datetime,
        workspace: CodexAgentWorkspaceSnapshot,
        existing: CodexWorkspaceSnapshot | None,
    ) -> CodexWorkspaceSnapshot:
        if existing is not None and existing.repo_fingerprint != workspace.repo_fingerprint:
            raise ValueError("项目身份绑定的目录发生变化，请使用新的项目身份。")
        return CodexWorkspaceSnapshot(
            workspace_id=existing.workspace_id if existing is not None else uuid4(),
            host_id=host_id,
            owner_subject_id=owner_subject_id,
            agent_workspace_key=workspace.key,
            display_name=workspace.display_name,
            repo_fingerprint=workspace.repo_fingerprint,
            default_branch=workspace.default_branch,
            worktree_policy=(
                existing.worktree_policy if existing is not None else GitWorktreePolicy()
            ),
            execution_preferences=(
                workspace.execution_preferences
                if workspace.execution_preferences is not None
                else existing.execution_preferences
                if existing is not None
                else CodexWorkspaceExecutionPreferences()
            ),
            is_pinned=existing.is_pinned if existing is not None else False,
            enabled=existing.enabled if existing is not None else True,
            retired_at=existing.retired_at if existing is not None else None,
            created_at=existing.created_at if existing is not None else captured_at,
            updated_at=captured_at,
            version=existing.version + 1 if existing is not None else 1,
        )

    def _build_thread_snapshot(
        self,
        *,
        raw_thread: AgentConversationSnapshotDetail,
        host_id: UUID,
        workspace_id: UUID,
        owner_subject_id: str,
        captured_at: datetime,
        existing: CodexThreadIndexSnapshot | None,
    ) -> CodexThreadIndexSnapshot:
        """合并 Agent 索引快照，同时保留服务端已确认的 turn 运行态。"""

        thread_id = raw_thread.thread_id
        raw_status = self._read_raw_thread_status(raw_thread.status)
        status = self._read_thread_status(raw_thread.status)
        if existing is not None and raw_status == "notLoaded":
            # Agent 索引快照尚未加载线程状态时，只能保留服务端权威投影；
            # 将其当作非 active 会把仍在运行的 turn 错误中断。
            status = existing.status
        title_source = raw_thread.title_source
        display_name = raw_thread.display_name
        if existing is not None and existing.title_source is CodexThreadTitleSource.MANUAL:
            title_source = existing.title_source
            display_name = existing.display_name
        runtime = existing.turn_runtime if existing is not None else None
        if (
            runtime is not None
            and runtime.phase
            in {
                CodexTurnPhase.COMPLETED,
                CodexTurnPhase.FAILED,
                CodexTurnPhase.INTERRUPTED,
            }
            and raw_thread.active_turn_id not in {None, runtime.turn_id}
        ):
            # 新 turn 必须等待实时事件重新认领 lease，不能复用已终态 turn 的代次。
            runtime = None
        if runtime is not None:
            # 快照不携带 lease fencing 信息，不能覆盖由实时事件确认的运行阶段。
            status = self._status_for_turn_runtime(runtime)
        recency_candidates = [raw_thread.recency_at]
        if existing is not None:
            recency_candidates.append(existing.recency_at)
        if runtime is not None:
            recency_candidates.append(runtime.last_activity_at)
        return CodexThreadIndexSnapshot(
            thread_index_id=existing.thread_index_id if existing is not None else uuid4(),
            host_id=host_id,
            workspace_id=workspace_id,
            owner_subject_id=owner_subject_id,
            upstream_thread_id=thread_id,
            display_name=display_name,
            title_source=title_source,
            model=raw_thread.model_id or (existing.model if existing is not None else None),
            model_provider=raw_thread.model_provider,
            reasoning_effort=existing.reasoning_effort if existing is not None else None,
            status=status,
            active_turn_id=(
                runtime.turn_id
                if runtime is not None
                and runtime.phase
                not in {
                    CodexTurnPhase.COMPLETED,
                    CodexTurnPhase.FAILED,
                    CodexTurnPhase.INTERRUPTED,
                }
                else raw_thread.active_turn_id
                or (
                    existing.active_turn_id if existing is not None and status == "active" else None
                )
            ),
            turn_runtime=runtime,
            archived=raw_thread.archived,
            is_pinned=existing.is_pinned if existing is not None else False,
            source_kind=raw_thread.source_kind,
            created_at=raw_thread.created_at,
            recency_at=max(recency_candidates),
            updated_at=captured_at,
            last_synced_at=captured_at,
        )

    @staticmethod
    def _status_for_turn_runtime(runtime: CodexTurnRuntime) -> CodexThreadStatus:
        """将不含正文的权威运行阶段投影为旧会话状态契约。"""

        return thread_status_for_phase(runtime.phase)

    def _read_thread_status(self, value: JsonValue | None) -> CodexThreadStatus:
        status = self._read_raw_thread_status(value)
        if status in {"active", "inProgress"}:
            return CodexThreadStatus.ACTIVE
        if status in {"interrupted", "cancelled"}:
            return CodexThreadStatus.INTERRUPTED
        if status in {"failed", "systemError"}:
            return CodexThreadStatus.FAILED
        if status in {"idle", "completed"}:
            return CodexThreadStatus.IDLE
        return CodexThreadStatus.UNKNOWN

    @staticmethod
    def _read_raw_thread_status(value: JsonValue | None) -> str | None:
        """读取 Agent 快照原始状态，保留 ``notLoaded`` 的专用语义。"""

        status: str | None = None
        if isinstance(value, Mapping):
            status_type = cast(Mapping[str, object], value).get("type")
            if isinstance(status_type, str):
                status = status_type
        elif isinstance(value, str):
            status = value
        return status
