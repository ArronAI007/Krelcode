"""Remote Agent task binding, event mapping and control contracts."""

from __future__ import annotations

import asyncio
from typing import Any

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.delegation import (
    DelegationContract,
    DelegationResult,
    DelegationStatus,
)
from krelcode.contracts.remote_agent import RemoteTaskBinding, RemoteTaskRequest
from krelcode.contracts.remote_wire import RemoteTaskControl, RemoteTaskEventKind, RemoteTaskStatus
from krelcode.scheduling.daemon.client_agents import RemoteAgentHandle
from krelcode.scheduling.daemon.remote_task import DaemonRemoteAgentTransport
from krelcode.scheduling.subagent.feed import AgentFeedEntry, AgentFeedPage


class FakeManager:
    def __init__(self) -> None:
        self.handle: RemoteAgentHandle | None = None
        self.feed_page = AgentFeedPage(
            agent_id="agent-1",
            entries=(
                AgentFeedEntry(
                    agent_id="agent-1",
                    sequence=3,
                    kind="tool_progress",
                    text="running tests",
                    ts=10.0,
                    data={"tool_call_id": "call-1"},
                ),
                AgentFeedEntry(
                    agent_id="agent-1",
                    sequence=4,
                    kind="artifact_created",
                    text="report ready",
                    ts=11.0,
                    data={"artifact_refs": ["artifact://report"]},
                ),
            ),
            after_sequence=2,
            latest_sequence=4,
        )
        self.actions: list[str] = []

    async def spawn(self, task: str, **kwargs: Any) -> RemoteAgentHandle:
        local_task_id = str(kwargs.get("local_task_id") or "")
        self.handle = RemoteAgentHandle(
            id="agent-1",
            task=task,
            status="running",
            definition="reviewer",
            latest_sequence=2,
            local_task_id=local_task_id,
            remote_agent_id="reviewer",
            remote_task_binding=RemoteTaskBinding(
                local_task_id=local_task_id,
                remote_task_id="agent-1",
                agent_id="reviewer",
                protocol="krelcode-daemon",
                event_cursor=2,
            ),
        )
        return self.handle

    def get(self, agent_id: str) -> RemoteAgentHandle | None:
        if self.handle is not None and self.handle.id == agent_id:
            return self.handle
        return None

    def feed(
        self,
        agent_id: str,
        after_sequence: int = 0,
        limit: int = 200,
    ) -> AgentFeedPage:
        assert agent_id == "agent-1"
        assert after_sequence == 2
        assert limit == 20
        return self.feed_page

    async def pause(self, agent_id: str) -> RemoteAgentHandle:
        self.actions.append("pause")
        assert self.handle is not None
        self.handle.status = "paused"
        return self.handle

    async def resume(self, agent_id: str) -> RemoteAgentHandle:
        self.actions.append("resume")
        assert self.handle is not None
        self.handle.status = "running"
        return self.handle

    async def kill(self, agent_id: str) -> RemoteAgentHandle:
        self.actions.append("cancel")
        assert self.handle is not None
        self.handle.status = "cancelled"
        self.handle.error = "cancelled by parent"
        return self.handle

    async def retry(self, agent_id: str, definition: str = "") -> RemoteAgentHandle:
        self.actions.append("retry")
        assert self.handle is not None
        return self.handle

    async def wait(
        self,
        agent_id: str,
        timeout: float | None = None,
    ) -> RemoteAgentHandle:
        assert self.handle is not None
        self.handle.status = "completed"
        self.handle.result = "all checks passed"
        self.handle.delegation_result = DelegationResult(
            delegation_id="delegation-1",
            agent_id="agent-1",
            status=DelegationStatus.ACCEPTED,
            summary="all checks passed",
            structured_output={"checks": ["pytest"]},
            accepted=True,
            contract_hash="hash-1",
        )
        return self.handle


def _request() -> RemoteTaskRequest:
    application = ApplicationRequestFactory.from_input_source(
        "sdk", goal="review patch")
    contract = DelegationContract(objective="review patch")
    return RemoteTaskRequest(
        local_task_id="task-local-1",
        agent_id="reviewer",
        contract=contract,
        application=application,
        tenant_id="tenant-1",
        principal_id="user-1",
        session_id="session-1",
        trace_id="trace-1",
        idempotency_key="idem-1",
    )


def test_remote_task_submit_maps_local_and_remote_ids() -> None:
    manager = FakeManager()
    transport = DaemonRemoteAgentTransport(manager)

    descriptor = asyncio.run(transport.describe("reviewer"))
    binding = asyncio.run(transport.submit(_request()))

    assert descriptor.protocol == "krelcode-daemon"
    assert descriptor.agent_id == "reviewer"
    assert binding.local_task_id == "task-local-1"
    assert binding.remote_task_id == "agent-1"
    assert binding.agent_id == "reviewer"
    assert binding.tenant_id == ""
    assert binding.idempotency_key == "idem-1"
    assert binding.communication_negotiation is not None
    assert binding.communication_contract.semantics.value == "s3_task_handle"
    assert binding.admission is not None
    assert binding.admission.accepted


def test_remote_task_events_preserve_cursor_and_artifacts() -> None:
    transport = DaemonRemoteAgentTransport(FakeManager())
    binding = asyncio.run(transport.submit(_request()))

    page = asyncio.run(transport.events(
        binding, after_sequence=2, limit=20))

    assert [event.kind for event in page.events] == [
        RemoteTaskEventKind.PROGRESS,
        RemoteTaskEventKind.ARTIFACT,
    ]
    assert page.events[1].artifact_refs == ("artifact://report",)
    assert page.binding.event_cursor == 4
    assert page.next_sequence == 4


def test_remote_task_control_and_wait_share_the_same_contract() -> None:
    manager = FakeManager()
    transport = DaemonRemoteAgentTransport(manager)
    binding = asyncio.run(transport.submit(_request()))

    paused = asyncio.run(transport.control(binding, RemoteTaskControl.PAUSE))
    resumed = asyncio.run(transport.control(
        paused.binding, RemoteTaskControl.RESUME))
    completed = asyncio.run(transport.wait(
        resumed.binding, timeout=1.0))

    assert paused.status is RemoteTaskStatus.PAUSED
    assert resumed.status is RemoteTaskStatus.RUNNING
    assert completed.status is RemoteTaskStatus.COMPLETED
    assert completed.result is not None
    assert completed.result.structured_output == {"checks": ["pytest"]}
    assert manager.actions == ["pause", "resume"]


def test_remote_task_binding_round_trip() -> None:
    binding = RemoteTaskBinding(
        local_task_id="task-local",
        remote_task_id="remote-1",
        agent_id="reviewer",
        event_cursor=7,
        metadata={"source": "test"},
    )

    restored = RemoteTaskBinding.from_mapping(binding.to_dict())

    assert restored.local_task_id == "task-local"
    assert restored.remote_task_id == "remote-1"
    assert restored.event_cursor == 7
    assert restored.metadata["source"] == "test"
