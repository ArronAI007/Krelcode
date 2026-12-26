"""Durable wait records, external-event inbox and wake behavior."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.decision.agent.turn.tool.external_events import LocalExternalEventBroker
from krelcode.contracts.external_event import ExternalEvent
from krelcode.contracts.waiting import (
    WaitRecord,
    WaitRecordStatus,
    WaitTimeoutAction,
)
from krelcode.contracts.tool import ToolContext, ToolServices
from krelcode.state.storage.external_event_inbox import LocalExternalEventInbox
from krelcode.state.storage.wait_store import LocalWaitRecordStore
from krelcode.execution.tools.builtin.external_event import ExternalEventWaitTool


def test_wait_record_store_persists_and_resolves(tmp_path: Path) -> None:
    path = tmp_path / "waits.json"
    store = LocalWaitRecordStore(path)
    record = store.create(WaitRecord(
        wait_id="wait-1",
        task_id="task-1",
        session_id="session-1",
        kind="external_event",
        resume_token="token-1",
        timeout_action=WaitTimeoutAction.ESCALATE,
    ))
    reloaded = LocalWaitRecordStore(path).find_by_token("token-1")

    assert reloaded is not None
    assert reloaded.wait_id == record.wait_id
    resolved = LocalWaitRecordStore(path).resolve("wait-1")
    assert resolved is not None
    assert resolved.status is WaitRecordStatus.RESOLVED


def test_external_event_inbox_survives_broker_recreation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "events.json"
    first = LocalExternalEventBroker(
        inbox=LocalExternalEventInbox(path),
    )

    async def publish() -> None:
        await first.publish(ExternalEvent(
            event_id="event-1",
            event_type="business.ready",
            resume_token="token-1",
            payload={"ok": True},
        ))

    asyncio.run(publish())
    second = LocalExternalEventBroker(
        inbox=LocalExternalEventInbox(path),
    )
    event = asyncio.run(second.wait("token-1", timeout=1))

    assert event is not None
    assert event.event_id == "event-1"
    assert asyncio.run(second.wait("token-1", timeout=0.01)) is None


def test_external_event_tool_enters_and_leaves_waiting(
    tmp_path: Path,
) -> None:
    broker = LocalExternalEventBroker()
    transitions: list[str] = []
    ctx = ToolContext(
        workspace_root=tmp_path,
        services=ToolServices(external_events=broker),
    )
    async def waiting(condition):
        transitions.append(f"wait:{condition.kind.value}")

    async def resume(token: str):
        transitions.append(f"resume:{token}")

    ctx.waiting_emitter = waiting
    ctx.resume_emitter = resume

    async def scenario() -> None:
        await broker.publish(ExternalEvent(
            event_id="event-wait",
            event_type="ready",
            resume_token="token-wait",
        ))
        result = await ExternalEventWaitTool().execute(
            {
                "resume_token": "token-wait",
                "event_type": "ready",
                "timeout": 1,
            },
            ctx,
        )
        assert not result.is_error

    asyncio.run(scenario())
    assert transitions == ["wait:external_event", "resume:token-wait"]
