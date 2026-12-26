"""Call, Session and Task identities are correlated across durable events."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.query import QueryEngine
from krelcode.core.events import EventBus
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.session.manager import inspect_session
from krelcode.state.session.recorder import SessionRecorder
from krelcode.state.storage.event_log import LocalEventLog
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def test_query_events_and_session_log_keep_call_session_task_identity(
    tmp_path: Path,
) -> None:
    bus = EventBus()
    loop = AgentLoop(
        llm=MockProvider(scripted=["done"]),
        registry=ToolRegistry(),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        bus=bus,
        system_prompt="SYS",
    )
    path = tmp_path / ".krelcode" / "sessions" / "session.jsonl"
    recorder = SessionRecorder(
        path,
        lambda: loop.history,
        metadata={"session_id": "session-correlation"},
    )
    recorder.attach(bus)

    async def scenario() -> tuple[str, list[object], tuple[object, ...]]:
        query = QueryEngine(loop).start(
            "hello",
            task_id="task-correlation",
            parent_task_id="task-parent",
            idempotency_key="idem-correlation",
            call_id="call-correlation",
            session_id="session-correlation",
        )
        events = [event async for event in query.events]
        answer = await query.wait()
        return answer, events, query.read_events()

    answer, events, journal = asyncio.run(scenario())
    recorder.detach()

    assert answer == "done"
    assert events
    assert all(
        event.task_id == "task-correlation"
        and event.parent_task_id == "task-parent"
        and event.call_id == "call-correlation"
        and event.session_id == "session-correlation"
        for event in events
    )
    assert journal
    first_payload = journal[0]["payload"]
    assert isinstance(first_payload, dict)
    assert first_payload["call_id"] == "call-correlation"
    assert first_payload["session_id"] == "session-correlation"

    entries = LocalEventLog(path).read()
    user_input = next(
        entry for entry in entries if entry.event_type == "user_input")
    assert user_input.session_id == "session-correlation"
    assert user_input.task_id == "task-correlation"
    assert user_input.parent_task_id == "task-parent"
    assert user_input.call_id == "call-correlation"

    finished = next(
        entry for entry in entries if entry.event_type == "run_finished")
    assert finished.task_id == "task-correlation"
    assert finished.call_id == "call-correlation"
    assert finished.session_id == "session-correlation"
    info = inspect_session(path)
    assert info is not None
    assert info.task_ids == ("task-correlation",)
    assert info.call_ids == ("call-correlation",)
