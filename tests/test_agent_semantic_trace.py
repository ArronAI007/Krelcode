"""Canonical Agent semantic span hierarchy tests."""

from __future__ import annotations

from types import SimpleNamespace

from krelcode.agent.context.compaction_attempt import (
    compaction_attempt_keys,
    compaction_summary_attempt,
)
from krelcode.core.events import RunFinished, RunStarted
from krelcode.core.redact import SecretRedactor
from krelcode.observability.models import EventEnvelope
from krelcode.observability.otel_semconv import OTelSemanticMapper
from krelcode.observability.projection import EventProjector
from krelcode.observability.semantic_trace import build_semantic_trace


TRACE_ID = "a" * 32


def event(
    sequence: int,
    name: str,
    *,
    timestamp: float,
    kind: str = "event",
    payload: dict[str, object] | None = None,
    span_id: str = "",
    parent_span_id: str = "",
    attempt_id: str = "",
) -> EventEnvelope:
    return EventEnvelope(
        run_id="run-1",
        sequence=sequence,
        timestamp=timestamp,
        source_timestamp=timestamp,
        observed_at=timestamp,
        event_id=f"event-{sequence}",
        trace_id=TRACE_ID,
        session_id="session-1",
        span_id=span_id,
        parent_span_id=parent_span_id,
        attempt_id=attempt_id,
        kind=kind,
        name=name,
        payload=payload or {},
    )


def by_kind(trace, kind: str):
    return [span for span in trace.spans if span.kind.value == kind]


def test_semantic_trace_matches_real_call_hierarchy() -> None:
    events = [
        event(1, "run_started", timestamp=1.0, kind="run", payload={
            "task_id": "task-1",
            "workflow": {
                "id": "bug-fix",
                "title": "Bug fix",
                "version": "1",
                "task_type": "bug_fix",
            },
        }),
        event(2, "step_started", timestamp=1.1, kind="step", payload={"step": 1}),
        event(3, "llm_attempt_completed", timestamp=2.0, kind="model", payload={
            "call_id": "call-1",
            "attempt_id": "call-1:attempt:0:abcd",
            "attempt_index": 0,
            "provider": "mock",
            "model": "mock-model",
            "outcome": "completed",
            "started_at": 1.2,
            "finished_at": 2.0,
            "ttft_ms": 100.0,
            "input_tokens": 10,
            "output_tokens": 5,
            "usage_source": "provider",
        }, span_id="call-1:attempt:0:abcd", attempt_id="call-1:attempt:0:abcd"),
        event(4, "tool_call_started", timestamp=2.1, kind="tool", payload={
            "tool_call": {
                "id": "tool-1",
                "name": "knowledge_search",
                "arguments": {"query": "x"},
            },
        }),
        event(5, "security_decision_recorded", timestamp=2.15, kind="permission", payload={
            "tool_call_id": "tool-1",
            "security": {"decision": "allow", "trace_id": TRACE_ID},
        }),
        event(6, "approval_requested", timestamp=2.2, kind="permission", payload={
            "request_id": "approval-1",
            "tool_call": {"id": "tool-1", "name": "knowledge_search"},
            "reason": "policy",
        }),
        event(7, "approval_resolved", timestamp=2.5, kind="approval", payload={
            "request_id": "approval-1",
            "decision": "approved",
        }),
        event(8, "knowledge_loaded", timestamp=2.6, payload={
            "document_ids": ["doc-1"],
            "tokens": 12,
            "query_digest": "f" * 64,
            "query_chars": 24,
            "retrieval_ms": 200.0,
            "status": "ok",
        }),
        event(9, "memory_loaded", timestamp=2.7, kind="memory", payload={
            "entry_ids": ["memory-1"],
            "tokens": 8,
            "retrieval_ms": 50.0,
            "status": "ok",
        }),
        event(10, "tool_call_completed", timestamp=3.0, kind="tool", payload={
            "tool_call": {"id": "tool-1", "name": "knowledge_search"},
            "is_error": False,
            "execution": {
                "runtime": "local",
                "status": "success",
                "started_at": 2.4,
                "ended_at": 3.0,
                "side_effect_observed": False,
            },
        }),
        event(11, "context_compressed", timestamp=3.2, kind="context", payload={
            "before_tokens": 100,
            "after_tokens": 50,
            "strategy": "structured_summary",
            "summary_source": "model",
            "summary_attempt": {
                "call_id": "compact-call",
                "attempt_id": "compact-call:attempt:0:efgh",
                "provider": "mock",
                "model": "mock-model",
                "outcome": "completed",
                "started_at": 3.05,
                "finished_at": 3.15,
            },
        }),
        event(12, "run_finished", timestamp=4.0, kind="run", payload={}),
    ]

    trace = build_semantic_trace(events)
    entry = by_kind(trace, "ENTRY")[0]
    agent = by_kind(trace, "AGENT")[0]
    workflow = by_kind(trace, "WORKFLOW")[0]
    step = by_kind(trace, "STEP")[0]
    llm = by_kind(trace, "LLM")[0]
    tool = by_kind(trace, "TOOL")[0]
    guardrails = by_kind(trace, "GUARDRAIL")
    hitl = by_kind(trace, "HITL")[0]
    retrieval = by_kind(trace, "RETRIEVAL")[0]
    memory = by_kind(trace, "MEMORY")[0]
    compaction = by_kind(trace, "COMPACTION")[0]
    compaction_llm = by_kind(trace, "LLM")[1]

    assert entry.parent_span_id == ""
    assert agent.parent_span_id == entry.span_id
    assert workflow.parent_span_id == agent.span_id
    assert step.parent_span_id == workflow.span_id
    assert llm.parent_span_id == step.span_id
    assert tool.parent_span_id == step.span_id
    assert guardrails[0].parent_span_id == tool.span_id
    assert hitl.parent_span_id == tool.span_id
    assert retrieval.parent_span_id == tool.span_id
    assert round(retrieval.duration_ms or 0.0) == 200
    assert "24 query chars" in retrieval.input_summary
    assert memory.parent_span_id == tool.span_id
    assert round(memory.duration_ms or 0.0) == 50
    assert compaction.parent_span_id == step.span_id
    assert compaction_llm.parent_span_id == compaction.span_id
    assert tool.started_at == 2.4
    assert tool.ended_at == 3.0
    assert tool.status.value == "succeeded"
    assert "1 argument" in tool.input_summary
    assert "0 output chars" in tool.output_summary
    assert "5 output tokens" in llm.output_summary
    mapped = OTelSemanticMapper().map_span(tool)
    assert mapped["kind"] == "TOOL"
    assert mapped["attributes"]["gen_ai.operation.name"] == "execute_tool"
    assert entry.status.value == "succeeded"
    assert agent.status.value == "succeeded"


def test_subagent_agent_and_children_are_nested_under_dispatch_tool() -> None:
    events = [
        event(1, "run_started", timestamp=1.0, kind="run", payload={}),
        event(2, "step_started", timestamp=1.05, kind="step", payload={"step": 1}),
        event(3, "tool_call_started", timestamp=1.1, kind="tool", payload={
            "tool_call": {"id": "spawn-1", "name": "spawn_agent"},
        }),
        event(4, "subagent_spawned", timestamp=1.2, kind="subagent", payload={
            "agent_id": "a1",
            "task": "inspect",
            "definition": "researcher",
            "delegation_id": "delegation-1",
            "parent_tool_call_id": "spawn-1",
        }),
        event(5, "subagent_feed_updated", timestamp=1.3, kind="subagent", payload={
            "agent_id": "a1",
            "sequence": 1,
            "kind": "step_started",
            "data": {"step": 1},
        }),
        event(6, "subagent_feed_updated", timestamp=2.0, kind="subagent", payload={
            "agent_id": "a1",
            "sequence": 2,
            "kind": "llm_completed",
            "data": {
                "attempt_id": "child:attempt:0",
                "model": "mock-model",
                "outcome": "completed",
                "started_at": 1.4,
                "finished_at": 1.9,
            },
        }),
        event(7, "subagent_feed_updated", timestamp=2.1, kind="subagent", payload={
            "agent_id": "a1",
            "sequence": 3,
            "kind": "tool_started",
            "data": {"tool_call_id": "child-tool", "tool_name": "read_file"},
        }),
        event(8, "subagent_feed_updated", timestamp=2.5, kind="subagent", payload={
            "agent_id": "a1",
            "sequence": 4,
            "kind": "tool_completed",
            "data": {
                "tool_call_id": "child-tool",
                "tool_name": "read_file",
                "is_error": False,
                "execution": {
                    "status": "success",
                    "started_at": 2.15,
                    "ended_at": 2.5,
                },
            },
        }),
        event(9, "subagent_finished", timestamp=3.0, kind="subagent", payload={
            "agent_id": "a1",
            "status": "completed",
            "accepted": True,
        }),
        event(10, "tool_call_completed", timestamp=3.1, kind="tool", payload={
            "tool_call": {"id": "spawn-1", "name": "spawn_agent"},
            "is_error": False,
            "execution": {"status": "success", "started_at": 1.1, "ended_at": 3.1},
        }),
        event(11, "run_finished", timestamp=3.2, kind="run", payload={}),
    ]

    trace = build_semantic_trace(events)
    dispatch = next(span for span in trace.spans if span.span_id.endswith("spawn-1"))
    child = next(
        span for span in trace.spans
        if span.kind.value == "AGENT"
        and span.attributes.get("agent_role") == "subagent"
    )
    child_steps = [
        span for span in trace.spans
        if span.kind.value == "STEP" and span.parent_span_id == child.span_id
    ]
    child_llm = [
        span for span in trace.spans
        if span.kind.value == "LLM" and span.parent_span_id == child_steps[0].span_id
    ]
    child_tool = [
        span for span in trace.spans
        if span.kind.value == "TOOL" and span.parent_span_id == child_steps[0].span_id
    ]

    assert child.parent_span_id == dispatch.span_id
    assert len(child_steps) == 1
    assert len(child_llm) == 1
    assert len(child_tool) == 1
    assert child_tool[0].started_at == 2.15
    assert child.status.value == "succeeded"


def test_cross_request_hitl_is_waiting_and_recovery_link_is_preserved() -> None:
    from krelcode.contracts.trace import TraceLink

    previous = TraceLink(
        trace_id="b" * 32,
        span_id="c" * 16,
        relation="resumed_from",
    )
    trace = build_semantic_trace([
        EventEnvelope(
            run_id="run-1",
            sequence=1,
            timestamp=1.0,
            source_timestamp=1.0,
            observed_at=1.0,
            event_id="event-1",
            trace_id=TRACE_ID,
            kind="run",
            name="run_started",
            payload={},
            trace_links=(previous,),
        ),
        event(2, "user_input_requested", timestamp=1.2, kind="interaction", payload={
            "request_id": "input-1",
            "prompt": "continue?",
        }),
        event(3, "run_cancelled", timestamp=1.4, kind="run", payload={}),
    ])

    hitl = by_kind(trace, "HITL")[0]
    entry = by_kind(trace, "ENTRY")[0]
    assert hitl.status.value == "waiting"
    assert entry.status.value == "cancelled"
    assert entry.links == (previous,)


def test_run_started_workflow_is_projected_into_semantic_trace() -> None:
    projector = EventProjector("run-1", SecretRedactor())
    started = projector.project(RunStarted(
        "fix bug",
        workflow={
            "id": "bug-fix",
            "title": "Bug fix",
            "version": "1",
            "task_type": "bug_fix",
        },
    ), 1)
    finished = projector.project(RunFinished("done"), 2)

    trace = build_semantic_trace((started, finished))
    workflow = by_kind(trace, "WORKFLOW")[0]
    assert workflow.name == "workflow bug-fix"
    assert workflow.attributes["task_type"] == "bug_fix"


def test_compaction_attempt_capture_uses_new_gateway_attempt() -> None:
    first = SimpleNamespace(attempt_id="attempt-1", call_id="call-1")
    second = SimpleNamespace(
        attempt_id="attempt-2",
        call_id="compact-call",
        attempt_index=0,
        provider="mock",
        model="mock-model",
        requested_model="mock-model",
        outcome="completed",
        started_at=1.0,
        finished_at=2.0,
        ttft_ms=100.0,
        total_duration_ms=1000.0,
        input_tokens=10,
        output_tokens=5,
        cache_read_tokens=0,
        cache_creation_tokens=0,
        usage_source="provider",
        settlement_status="settled",
        actual_cost_usd=0.001,
        error_kind="",
        recovery_action="",
    )
    llm = SimpleNamespace(metrics=SimpleNamespace(attempts=[first]))
    before = compaction_attempt_keys(llm)
    llm.metrics.attempts.append(second)

    captured = compaction_summary_attempt(llm, before)
    assert captured["call_id"] == "compact-call"
    assert captured["attempt_id"] == "attempt-2"
    assert captured["output_tokens"] == 5
