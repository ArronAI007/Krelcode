"""Phase 3 / G3: events carry a closed span tree that consumers can project directly."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.decision.agent.prompts import build_system_prompt
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.contracts.trace import TraceContext
from krelcode.core.events import (
    EventBus,
    LLMResponseReceived,
    LLMStreamDelta,
    RunFinished,
    RunStarted,
    StepStarted,
    TaskStateChanged,
    ToolCallCompleted,
    ToolCallStarted,
)
from krelcode.core.messages import Message, ToolCall
from krelcode.core.trace_ids import is_span_id, is_trace_id
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.observability.models import EventEnvelope
from krelcode.observability.semantic_trace import build_semantic_trace
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.read_file import ReadFileTool
from krelcode.execution.tools.registry import ToolRegistry


def _run_events(
    tmp_path: Path,
    *,
    trace: TraceContext | None = None,
) -> list[object]:
    (tmp_path / "calc.py").write_text("x = 1\n", encoding="utf-8")
    events: list[object] = []
    bus = EventBus()
    bus.subscribe(events.append)
    loop = AgentLoop(
        llm=MockProvider(scripted=[
            Message.assistant(tool_calls=[
                ToolCall("r1", "read_file", {"path": "calc.py"})]),
            "读完了。",
        ]),
        registry=ToolRegistry([ReadFileTool()]),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        bus=bus,
        system_prompt=build_system_prompt(),
    )
    if trace is not None:
        loop.set_observability_trace_context(trace)
    asyncio.run(loop.run("读一下 calc.py"))
    return events


def _only(events: list[object], kind: type) -> list[object]:
    return [event for event in events if isinstance(event, kind)]


def test_span_tree_is_closed_and_root_unique(tmp_path: Path) -> None:
    trace_id = "a" * 32
    root_span = "b" * 16
    events = _run_events(
        tmp_path,
        trace=TraceContext(trace_id=trace_id, span_id=root_span),
    )

    assert all(getattr(event, "trace_id", "") == trace_id for event in events)

    started = _only(events, RunStarted)
    assert len(started) == 1
    root = started[0]
    assert root.span_id == root_span
    assert root.parent_span_id == ""

    # turn-level events share one turn span whose parent is the root.
    task_states = _only(events, TaskStateChanged)
    assert task_states
    turn_spans = {event.span_id for event in task_states}
    assert len(turn_spans) == 1
    turn_span = next(iter(turn_spans))
    assert all(event.parent_span_id == root_span for event in task_states)

    # steps are distinct children of the turn.
    steps = _only(events, StepStarted)
    assert len(steps) >= 2
    step_spans = {event.span_id for event in steps}
    assert len(step_spans) == len(steps)
    assert all(event.parent_span_id == turn_span for event in steps)

    # tool start/finish share one span under the step that executed it.
    tool_started = _only(events, ToolCallStarted)
    tool_completed = _only(events, ToolCallCompleted)
    assert len(tool_started) == len(tool_completed) == 1
    assert tool_started[0].span_id == tool_completed[0].span_id
    assert tool_started[0].parent_span_id in step_spans

    # model events are grouped under a model span whose parent is a step.
    model_events = _only(events, LLMStreamDelta) + _only(events, LLMResponseReceived)
    assert model_events
    assert all(event.parent_span_id in step_spans for event in model_events)

    # every parent reference resolves inside the trace.
    known = {event.span_id for event in events if getattr(event, "span_id", "")}
    for event in events:
        parent = getattr(event, "parent_span_id", "")
        if parent:
            assert parent in known, f"{type(event).__name__} 的 parent 不存在: {parent}"

    # exactly one root span id across start and finish.
    roots = {
        event.span_id for event in events
        if getattr(event, "parent_span_id", "") == ""
    }
    assert roots == {root_span}
    assert _only(events, RunFinished)[0].span_id == root_span


def test_generated_ids_are_w3c_shaped(tmp_path: Path) -> None:
    events = _run_events(tmp_path)
    root = _only(events, RunStarted)[0]

    assert is_trace_id(root.trace_id)
    assert is_span_id(root.span_id)
    assert root.parent_span_id == ""


def test_semantic_trace_prefers_event_spans() -> None:
    def envelope(
        sequence: int,
        name: str,
        kind: str,
        *,
        span_id: str = "",
        payload: dict[str, object] | None = None,
    ) -> EventEnvelope:
        return EventEnvelope(
            run_id="run-1",
            sequence=sequence,
            timestamp=float(sequence),
            source_timestamp=float(sequence),
            observed_at=float(sequence),
            event_id=f"event-{sequence}",
            trace_id="a" * 32,
            session_id="session-1",
            span_id=span_id,
            parent_span_id="",
            kind=kind,
            name=name,
            payload=payload or {},
        )

    entry_span = "c" * 16
    tool_span = "d" * 16
    trace = build_semantic_trace([
        envelope(
            1, "run_started", "run",
            span_id=entry_span,
            payload={"task_id": "task-1"},
        ),
        envelope(
            2, "tool_call_started", "tool",
            span_id=tool_span,
            payload={"tool_call": {
                "id": "call-1",
                "name": "read_file",
                "arguments": {"path": "calc.py"},
            }},
        ),
        envelope(
            3, "tool_call_completed", "tool",
            span_id=tool_span,
            payload={
                "tool_call": {
                    "id": "call-1",
                    "name": "read_file",
                    "arguments": {"path": "calc.py"},
                },
                "is_error": False,
                "content": "x = 1",
            },
        ),
    ])

    run = [span for span in trace.spans if span.kind.value == "RUN"]
    entry = [span for span in trace.spans if span.kind.value == "ENTRY"]
    tools = [span for span in trace.spans if span.kind.value == "TOOL"]
    assert run and run[0].span_id == entry_span
    assert entry and entry[0].parent_span_id == entry_span
    assert tools and tools[0].span_id == tool_span
