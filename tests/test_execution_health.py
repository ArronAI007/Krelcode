"""Read-only execution health, visibility and efficiency projections."""

from __future__ import annotations

from krelcode.contracts.execution_health import VisibleOutputObservation
from krelcode.contracts.outcome import BusinessOutcome, OutcomeSource
from krelcode.observability.execution_health import (
    build_execution_health,
    build_session_usage,
)
from krelcode.observability.models import EventEnvelope
from krelcode.observability.semantic_trace import build_semantic_trace


TRACE_ID = "a" * 32


def event(
    sequence: int,
    name: str,
    timestamp: float,
    *,
    kind: str = "event",
    payload: dict[str, object] | None = None,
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
        attempt_id=attempt_id,
        kind=kind,
        name=name,
        payload=payload or {},
    )


def _trace():
    events = [
        event(1, "run_started", 10.0, kind="run", payload={
            "task_id": "task-1",
        }),
        event(2, "step_started", 10.1, kind="step", payload={"step": 1}),
        event(3, "llm_attempt_completed", 11.0, kind="model", payload={
            "call_id": "call-1",
            "attempt_id": "attempt-1",
            "attempt_index": 0,
            "provider": "mock",
            "model": "mock-model",
            "outcome": "completed",
            "started_at": 10.2,
            "finished_at": 11.0,
            "first_token_at": 10.4,
            "normal_finished_at": 11.0,
            "ttft_ms": 200.0,
            "input_tokens": 100,
            "output_tokens": 6,
            "cache_read_tokens": 40,
            "cache_creation_tokens": 10,
            "actual_cost_usd": 0.01,
            "usage_source": "provider",
            "settlement_status": "settled",
            "price_version": "price-v1",
            "provider_request_id": "provider-request-1",
            "upstream_http_status": 200,
            "failure_origin": "completed",
        }, attempt_id="attempt-1"),
        event(4, "tool_call_started", 11.1, kind="tool", payload={
            "tool_call": {
                "id": "tool-1",
                "name": "run_command",
                "arguments": {"command": "pytest"},
            },
        }),
        event(5, "tool_call_completed", 12.0, kind="tool", payload={
            "tool_call": {
                "id": "tool-1",
                "name": "run_command",
                "arguments": {"command": "pytest"},
            },
            "is_error": True,
            "execution": {
                "status": "failed",
                "error_category": "timeout",
                "started_at": 11.1,
                "ended_at": 12.0,
            },
        }),
        event(6, "llm_attempt_completed", 13.0, kind="model", payload={
            "call_id": "call-1",
            "attempt_id": "attempt-2",
            "attempt_index": 1,
            "provider": "backup",
            "model": "backup-model",
            "outcome": "completed",
            "started_at": 12.1,
            "finished_at": 13.0,
            "first_token_at": 12.3,
            "normal_finished_at": 13.0,
            "ttft_ms": 200.0,
            "input_tokens": 20,
            "output_tokens": 2,
            "actual_cost_usd": 0.02,
            "usage_source": "provider",
            "settlement_status": "settled",
            "price_version": "price-v1",
            "recovery_action": "fallback_target",
        }, attempt_id="attempt-2"),
        event(7, "tool_call_started", 13.1, kind="tool", payload={
            "tool_call": {
                "id": "tool-2",
                "name": "run_command",
                "arguments": {"command": "pytest"},
            },
        }),
        event(8, "tool_call_completed", 13.5, kind="tool", payload={
            "tool_call": {
                "id": "tool-2",
                "name": "run_command",
                "arguments": {"command": "pytest"},
            },
            "is_error": True,
            "execution": {
                "status": "failed",
                "error_category": "timeout",
                "started_at": 13.1,
                "ended_at": 13.5,
            },
        }),
        event(9, "run_finished", 14.0, kind="run", payload={
            "text": "finished after recovery",
        }),
    ]
    return events, build_semantic_trace(events)


def test_health_separates_first_failure_from_final_result() -> None:
    events, trace = _trace()
    outcome = BusinessOutcome(
        trace_id=TRACE_ID,
        task_id="task-1",
        status="failed",
        source=OutcomeSource.CI,
        outcome_id="outcome-1",
    )

    report = build_execution_health(
        trace,
        events=events,
        visible_outputs=(
            VisibleOutputObservation("progress", 10.5),
            VisibleOutputObservation("substantive", 11.8),
        ),
        business_outcome=outcome,
        request_started_at=10.0,
    )

    assert report.result.runtime_status == "succeeded"
    assert report.result.business_status == "failed"
    kind_roles = {item.kind: item.role for item in report.kind_health}
    assert kind_roles["ENTRY"] == "container"
    assert kind_roles["TOOL"] == "operation"
    assert report.result.business_accepted is False
    failure = report.result.first_failure
    assert failure is not None
    assert failure.kind == "TOOL"
    assert failure.error_kind == "timeout"
    assert failure.is_timeout is True
    assert failure.continued_after_failure is True
    assert [item.kind for item in failure.propagation] == [
        "TOOL", "STEP", "AGENT", "ENTRY", "RUN"]


def test_visibility_tpot_and_usage_are_derived_without_changing_source() -> None:
    events, trace = _trace()
    report = build_execution_health(
        trace,
        events=events,
        visible_outputs=(
            VisibleOutputObservation("progress", 10.5),
            VisibleOutputObservation("substantive", 11.8),
        ),
        request_started_at=10.0,
    )

    assert report.latency.model_ttft_ms == 200.0
    assert round(report.latency.first_visible_progress_ms or 0.0) == 500
    assert round(
        report.latency.first_substantive_output_ms or 0.0) == 1800
    assert round(report.latency.visible_after_model_ttft_ms or 0.0) == 1600
    assert report.latency.visibility_basis == "client_ack"
    first = report.model_performance.attempts[0]
    assert round(first.generation_duration_ms or 0.0) == 600
    assert round(first.tpot_ms or 0.0) == 120
    assert round(first.output_tokens_per_second or 0.0) == 10
    assert first.provider_request_id == "provider-request-1"
    assert first.upstream_http_status == 200
    assert first.failure_origin == "completed"
    assert report.usage.input_tokens == 120
    assert report.usage.output_tokens == 8
    assert report.usage.cache_read_tokens == 40
    assert report.usage.cache_creation_tokens == 10
    assert report.usage.actual_cost_usd == 0.03
    assert report.usage.complete is True
    assert len(report.agent_usage) == 1
    assert report.agent_usage[0].total_tokens == 128


def test_efficiency_keeps_actionable_coding_signals() -> None:
    events, trace = _trace()
    report = build_execution_health(trace, events=events)

    assert round(report.latency.first_visible_progress_ms or 0.0) == 1100
    assert round(
        report.latency.first_substantive_output_ms or 0.0) == 4000
    assert report.latency.visibility_basis == "user_facing_event_stream"
    assert report.efficiency.step_count == 1
    assert report.efficiency.llm_attempt_count == 2
    assert report.efficiency.tool_call_count == 2
    assert report.efficiency.tool_failure_count == 2
    assert report.efficiency.duplicate_tool_call_count == 1
    assert report.efficiency.repeated_failure_count == 1
    assert report.efficiency.llm_retry_count == 1
    assert report.efficiency.llm_fallback_count == 1


def test_session_usage_deduplicates_attempts_across_traces() -> None:
    _, first = _trace()
    second_events = [
        event(1, "run_started", 20.0, kind="run", payload={}),
        event(2, "llm_attempt_completed", 21.0, kind="model", payload={
            "call_id": "call-2",
            "attempt_id": "attempt-3",
            "provider": "mock",
            "model": "mock-model",
            "outcome": "completed",
            "started_at": 20.2,
            "finished_at": 21.0,
            "input_tokens": 10,
            "output_tokens": 5,
            "actual_cost_usd": 0.04,
            "usage_source": "provider",
            "settlement_status": "settled",
        }, attempt_id="attempt-3"),
        event(3, "run_finished", 21.1, kind="run"),
    ]
    second = build_semantic_trace(second_events)

    usage = build_session_usage(
        (first, second, first),
        session_id="session-1",
    )

    assert usage.scope == "session"
    assert usage.attempt_count == 3
    assert usage.input_tokens == 130
    assert usage.output_tokens == 13
    assert usage.actual_cost_usd == 0.07
    assert usage.complete is True


def test_agent_projection_keeps_subagent_cost_out_of_parent_own_cost() -> None:
    events = [
        event(1, "run_started", 1.0, kind="run"),
        event(2, "step_started", 1.05, kind="step", payload={"step": 1}),
        event(3, "tool_call_started", 1.1, kind="tool", payload={
            "tool_call": {"id": "spawn-1", "name": "spawn_agent"},
        }),
        event(4, "subagent_spawned", 1.2, kind="subagent", payload={
            "agent_id": "a1",
            "task": "inspect",
            "parent_tool_call_id": "spawn-1",
        }),
        event(5, "subagent_feed_updated", 1.3, kind="subagent", payload={
            "agent_id": "a1",
            "sequence": 1,
            "kind": "step_started",
            "data": {"step": 1},
        }),
        event(6, "subagent_feed_updated", 2.0, kind="subagent", payload={
            "agent_id": "a1",
            "sequence": 2,
            "kind": "llm_completed",
            "data": {
                "attempt_id": "child-attempt",
                "provider": "mock",
                "model": "mock-model",
                "outcome": "completed",
                "started_at": 1.4,
                "finished_at": 2.0,
                "input_tokens": 7,
                "output_tokens": 3,
                "actual_cost_usd": 0.02,
                "usage_source": "provider",
                "settlement_status": "settled",
            },
        }),
        event(7, "subagent_finished", 2.1, kind="subagent", payload={
            "agent_id": "a1",
            "status": "completed",
            "accepted": True,
        }),
        event(8, "tool_call_completed", 2.2, kind="tool", payload={
            "tool_call": {"id": "spawn-1", "name": "spawn_agent"},
            "is_error": False,
            "execution": {
                "status": "success",
                "started_at": 1.1,
                "ended_at": 2.2,
            },
        }),
        event(9, "run_finished", 2.3, kind="run"),
    ]
    trace = build_semantic_trace(events)
    report = build_execution_health(trace, events=events)

    assert report.usage.total_tokens == 10
    agents = {item.owner_name: item for item in report.agent_usage}
    assert agents["invoke_agent main"].total_tokens == 0
    child = next(
        item for item in report.agent_usage
        if item.metadata.get("agent_role") == "subagent"
    )
    assert child.total_tokens == 10
    assert child.actual_cost_usd == 0.02
