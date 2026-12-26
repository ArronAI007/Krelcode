"""Daemon-backed Channel task controls."""

from __future__ import annotations

import asyncio

from krelcode.scheduling.daemon.channel_adapter import DaemonChannelTaskPort
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.channel import (
    ChannelBinding,
    ChannelControlAction,
    ChannelIdentity,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelThreadRef,
)
from krelcode.contracts.identity import RuntimeIdentity


class FakeTaskClient:
    def __init__(self) -> None:
        self.submitted = []
        self.steered = []
        self.paused = []
        self.resumed = []
        self.cancelled = []
        self.interrupted = []
        self.approvals = []
        self.user_inputs = []

    async def submit(self, message, **kwargs):
        self.submitted.append((message, kwargs))
        return {"task_id": "task-1", "status": "queued"}

    async def steer(self, task_id, message):
        self.steered.append((task_id, message))
        return True

    async def pause(self, task_id):
        self.paused.append(task_id)
        return True

    async def resume(self, task_id):
        self.resumed.append(task_id)
        return True

    async def cancel(self, task_id):
        self.cancelled.append(task_id)
        return True

    async def interrupt_action(self, task_id, reason=""):
        self.interrupted.append((task_id, reason))
        return True

    async def resolve_approval(self, task_id, request_id, decision):
        self.approvals.append((task_id, request_id, decision))
        return True

    async def resolve_user_input(
        self, task_id, request_id, content, *, action="submit"
    ):
        self.user_inputs.append((task_id, request_id, content, action))
        return True

    async def events(self, task_id, *, after_sequence=0, limit=1_000):
        return [{"task_id": task_id, "sequence": after_sequence + 1}]


def test_daemon_channel_task_port_routes_controls() -> None:
    client = FakeTaskClient()
    port = DaemonChannelTaskPort(client)  # type: ignore[arg-type]
    binding = ChannelBinding(
        thread=ChannelThreadRef("feishu", "chat-1"),
        principal=RuntimeIdentity("alice", "tenant-1"),
        session_id="session-1",
    )
    event = ChannelInputEvent(
        thread=binding.thread,
        sender=ChannelIdentity("feishu", "ou-alice"),
        kind=ChannelInputKind.MESSAGE,
        text="fix bug",
        event_id="event-1",
    )
    request = ApplicationRequestFactory.from_input_source(
        "event", goal="fix bug")

    async def scenario() -> None:
        task_id, session_id = await port.submit(request, binding, event)
        assert (task_id, session_id) == ("task-1", "session-1")
        await port.steer(task_id, "narrow scope")
        assert await port.control(task_id, ChannelControlAction.PAUSE)
        assert await port.control(task_id, ChannelControlAction.RESUME)
        assert await port.control(task_id, ChannelControlAction.CANCEL)
        assert await port.control(
            task_id, ChannelControlAction.INTERRUPT_ACTION)
        assert await port.resolve_approval(task_id, "approval-1", "allow")
        assert await port.resolve_user_input(
            task_id, "input-1", "answer")
        events = await port.events(task_id)
        assert events[0]["task_id"] == "task-1"

    asyncio.run(scenario())

    assert client.submitted[0][0] == "fix bug"
    assert client.submitted[0][1]["idempotency_key"] == "event-1"
    assert client.steered == [("task-1", "narrow scope")]
    assert client.paused == ["task-1"]
    assert client.resumed == ["task-1"]
    assert client.cancelled == ["task-1"]
    assert client.interrupted == [
        ("task-1", "Channel requested action interrupt")]
    assert client.approvals == [("task-1", "approval-1", "allow")]
    assert client.user_inputs == [
        ("task-1", "input-1", "answer", "submit")]
