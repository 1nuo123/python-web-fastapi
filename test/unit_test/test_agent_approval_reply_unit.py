"""Agent 对 App Server 稳定审批 server request 的真实回复语义测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

from pydantic import JsonValue

from src.core.codex_contract.agent_protocol_contract import CodexAgentCommand
from src.core.codex_contract.agent_protocol_v2_contract import (
    AgentApprovalOpenedEventDetail,
    AgentEventDetail,
    AgentPendingApprovalSnapshot,
)
from src.core.codex_contract.approval_contract import CodexApprovalDecision
from src.infrastructure.codex_agent.agent_app_server_coordinator import AgentGenerationFence
from src.infrastructure.codex_agent.agent_approval_tracker import AgentApprovalTracker
from src.infrastructure.codex_agent.agent_control_channel import AgentControlChannel


class _RecordingSender:
    def __init__(self) -> None:
        self.opened: list[AgentPendingApprovalSnapshot] = []

    async def send(self, event: AgentEventDetail, instance_id: str) -> None:
        if isinstance(event, AgentApprovalOpenedEventDetail):
            self.opened.append(event.approval)


class _RecordingClient:
    def __init__(self) -> None:
        self.replies: list[tuple[object, JsonValue]] = []

    async def reply(self, request_id: object, result: JsonValue) -> None:
        self.replies.append((request_id, result))

    async def reply_error(
        self,
        _request_id: object,
        *,
        code: int,
        message: str,
    ) -> None:
        raise AssertionError(f"unexpected error reply: {code} {message}")


def _build_approval_test_channel(
    *,
    sender: _RecordingSender,
    client: _RecordingClient,
) -> AgentControlChannel:
    """构造只覆盖审批收发边界的 Agent 通道，避免启动真实进程和网络。"""

    channel = AgentControlChannel.__new__(AgentControlChannel)
    instance_id = str(uuid4())
    handle = SimpleNamespace(instance_id=instance_id, client=client)
    supervisor = SimpleNamespace(evaluation=SimpleNamespace(allowed_commands={"approval.decision"}))
    coordinator = SimpleNamespace(handle=handle, current_handle=handle, supervisor=supervisor)
    fence = AgentGenerationFence(connection_epoch=1, app_server_instance_id=instance_id)
    tracker = AgentApprovalTracker(
        fence=fence, event_emitter=sender.send, warning_emitter=channel._noop_approval_warning
    )
    setattr(channel, "_app_server_coordinator", coordinator)
    setattr(channel, "_fence", fence)
    setattr(channel, "_approval_tracker", tracker)
    setattr(channel, "_resolve_active_event_instance_id", lambda: instance_id)
    return channel


def test_approval_action_generation_hides_missing_amendment() -> None:
    """没有上游 amendment proposal 时不能向浏览器扩展命令动作。"""

    channel = AgentControlChannel.__new__(AgentControlChannel)

    assert channel._allowed_approval_actions(
        approval_kind="command",
        mapping={},
    ) == (
        CodexApprovalDecision.ACCEPT,
        CodexApprovalDecision.ACCEPT_FOR_SESSION,
        CodexApprovalDecision.DECLINE,
        CodexApprovalDecision.CANCEL,
    )
    assert channel._allowed_approval_actions(
        approval_kind="file_change",
        mapping={},
    ) == (
        CodexApprovalDecision.ACCEPT,
        CodexApprovalDecision.ACCEPT_FOR_SESSION,
        CodexApprovalDecision.DECLINE,
        CodexApprovalDecision.CANCEL,
    )


def test_command_and_file_change_base_decisions_reply_with_official_value() -> None:
    """不带 proposal 的 command/file change 决定逐一保持冻结字符串值。"""

    async def scenario() -> None:
        cases = (
            ("item/commandExecution/requestApproval", "accept"),
            ("item/commandExecution/requestApproval", "acceptForSession"),
            ("item/commandExecution/requestApproval", "decline"),
            ("item/commandExecution/requestApproval", "cancel"),
            ("item/fileChange/requestApproval", "accept"),
            ("item/fileChange/requestApproval", "acceptForSession"),
            ("item/fileChange/requestApproval", "decline"),
            ("item/fileChange/requestApproval", "cancel"),
        )
        for request_id, (method, decision) in enumerate(cases, start=20):
            host_id = uuid4()
            sender = _RecordingSender()
            client = _RecordingClient()
            channel = _build_approval_test_channel(
                sender=sender,
                client=client,
            )
            params: dict[str, JsonValue] = {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "item-1",
            }
            if method == "item/fileChange/requestApproval":
                params["fileChanges"] = {"notes.txt": {"type": "modified", "addedLines": 1}}
            await channel._accept_app_server_request(request_id, method, params)
            opened = sender.opened[0]
            await channel._reply_approval(
                CodexAgentCommand(
                    command_id=uuid4(),
                    operation_id=uuid4(),
                    host_id=host_id,
                    request_digest="f" * 64,
                    command_type="approval.decision",
                    params={
                        "approvalId": str(opened.approval_id),
                        "approvalVersion": opened.version,
                        "decision": decision,
                    },
                    deadline=opened.expires_at,
                )
            )
            assert client.replies == [(request_id, {"decision": decision})]

    asyncio.run(scenario())


def test_permissions_accept_once_maps_to_turn_scope() -> None:
    async def scenario() -> None:
        host_id = uuid4()
        sender = _RecordingSender()
        client = _RecordingClient()
        channel = _build_approval_test_channel(
            sender=sender,
            client=client,
        )
        requested_permissions: dict[str, JsonValue] = {
            "network": {"enabled": True},
            "fileSystem": {
                "write": ["C:\\private\\outside-workspace"],
            },
        }

        await channel._accept_app_server_request(
            7,
            "item/permissions/requestApproval",
            {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "item-1",
                "cwd": "C:\\private\\workspace",
                "reason": "需要额外权限",
                "permissions": requested_permissions,
            },
        )
        opened = sender.opened[0]
        assert opened.approval_kind == "permissions"
        assert opened.display.risk_level == "high"
        assert "private" not in opened.model_dump_json()
        assert opened.display.allowed_actions == (
            "accept",
            "acceptForSession",
            "decline",
        )

        await channel._reply_approval(
            CodexAgentCommand(
                command_id=uuid4(),
                operation_id=uuid4(),
                host_id=host_id,
                request_digest="a" * 64,
                command_type="approval.decision",
                params={
                    "approvalId": str(opened.approval_id),
                    "approvalVersion": opened.version,
                    "decision": "accept",
                },
                deadline=opened.expires_at,
            )
        )

        assert client.replies == [
            (
                7,
                {
                    "permissions": requested_permissions,
                    "scope": "turn",
                },
            )
        ]

    asyncio.run(scenario())


def test_permissions_accept_session_maps_to_session_scope() -> None:
    async def scenario() -> None:
        host_id = uuid4()
        sender = _RecordingSender()
        client = _RecordingClient()
        channel = _build_approval_test_channel(
            sender=sender,
            client=client,
        )

        await channel._accept_app_server_request(
            8,
            "item/permissions/requestApproval",
            {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "item-1",
                "cwd": "C:\\workspace",
                "permissions": {"network": {"enabled": True}},
            },
        )
        opened = sender.opened[0]
        await channel._reply_approval(
            CodexAgentCommand(
                command_id=uuid4(),
                operation_id=uuid4(),
                host_id=host_id,
                request_digest="b" * 64,
                command_type="approval.decision",
                params={
                    "approvalId": str(opened.approval_id),
                    "approvalVersion": opened.version,
                    "decision": "acceptForSession",
                },
                deadline=opened.expires_at,
            )
        )

        assert client.replies == [
            (8, {"permissions": {"network": {"enabled": True}}, "scope": "session"})
        ]

    asyncio.run(scenario())


def test_permissions_decline_maps_to_empty_profile() -> None:
    async def scenario() -> None:
        host_id = uuid4()
        sender = _RecordingSender()
        client = _RecordingClient()
        channel = _build_approval_test_channel(
            sender=sender,
            client=client,
        )

        await channel._accept_app_server_request(
            11,
            "item/permissions/requestApproval",
            {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "item-1",
                "cwd": "C:\\workspace",
                "permissions": {"network": {"enabled": True}},
            },
        )
        opened = sender.opened[0]
        await channel._reply_approval(
            CodexAgentCommand(
                command_id=uuid4(),
                operation_id=uuid4(),
                host_id=host_id,
                request_digest="e" * 64,
                command_type="approval.decision",
                params={
                    "approvalId": str(opened.approval_id),
                    "approvalVersion": opened.version,
                    "decision": "decline",
                },
                deadline=opened.expires_at,
            )
        )

        assert client.replies == [(11, {"permissions": {}, "scope": "turn"})]

    asyncio.run(scenario())


def test_command_amendment_reply_uses_only_the_pending_official_proposal() -> None:
    async def scenario() -> None:
        host_id = uuid4()
        sender = _RecordingSender()
        client = _RecordingClient()
        channel = _build_approval_test_channel(
            sender=sender,
            client=client,
        )

        await channel._accept_app_server_request(
            9,
            "item/commandExecution/requestApproval",
            {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "item-1",
                "command": "npm test",
                "proposedExecpolicyAmendment": ["npm test"],
            },
        )
        opened = sender.opened[0]
        assert "acceptWithExecpolicyAmendment" in opened.display.allowed_actions
        await channel._reply_approval(
            CodexAgentCommand(
                command_id=uuid4(),
                operation_id=uuid4(),
                host_id=host_id,
                request_digest="c" * 64,
                command_type="approval.decision",
                params={
                    "approvalId": str(opened.approval_id),
                    "approvalVersion": opened.version,
                    "decision": "acceptWithExecpolicyAmendment",
                },
                deadline=opened.expires_at,
            )
        )

        assert client.replies == [
            (
                9,
                {
                    "decision": {
                        "acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["npm test"]}
                    }
                },
            )
        ]

    asyncio.run(scenario())


def test_command_network_amendment_reply_uses_the_single_official_proposal() -> None:
    async def scenario() -> None:
        host_id = uuid4()
        sender = _RecordingSender()
        client = _RecordingClient()
        channel = _build_approval_test_channel(
            sender=sender,
            client=client,
        )

        await channel._accept_app_server_request(
            10,
            "item/commandExecution/requestApproval",
            {
                "threadId": "thread-1",
                "turnId": "turn-1",
                "itemId": "item-1",
                "command": "curl https://api.example.com",
                "proposedNetworkPolicyAmendments": [{"action": "allow", "host": "api.example.com"}],
            },
        )
        opened = sender.opened[0]
        assert "applyNetworkPolicyAmendment" in opened.display.allowed_actions
        await channel._reply_approval(
            CodexAgentCommand(
                command_id=uuid4(),
                operation_id=uuid4(),
                host_id=host_id,
                request_digest="d" * 64,
                command_type="approval.decision",
                params={
                    "approvalId": str(opened.approval_id),
                    "approvalVersion": opened.version,
                    "decision": "applyNetworkPolicyAmendment",
                },
                deadline=opened.expires_at,
            )
        )

        assert client.replies == [
            (
                10,
                {
                    "decision": {
                        "applyNetworkPolicyAmendment": {
                            "network_policy_amendment": {
                                "action": "allow",
                                "host": "api.example.com",
                            }
                        }
                    }
                },
            )
        ]

    asyncio.run(scenario())
