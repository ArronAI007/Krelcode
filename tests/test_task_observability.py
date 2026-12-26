"""Gateway/Runtime joint metrics and authoritative Task cost reports."""

from __future__ import annotations

import pytest

from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_request import GatewayCorrelation
from krelcode.contracts.runtime_state import (
    RuntimeLease,
    RuntimeTaskState,
    RuntimeTaskStatus,
)
from krelcode.contracts.task_observability import (
    TaskCostComponent,
    TaskCostEntry,
    TaskRuntimeObservation,
)
from krelcode.scheduling.gateway.runtime_metrics import build_task_runtime_metrics
from krelcode.scheduling.gateway.task_cost import build_task_cost_report
from krelcode.scheduling.gateway.agent import AgentGateway


def _correlation(task_id: str) -> GatewayCorrelation:
    return GatewayCorrelation(
        request_id=f"request-{task_id}",
        task_id=task_id,
        session_id="session-1",
        turn_id="turn-1",
    )


def _attempt(
    task_id: str,
    *,
    attempt_id: str,
    cost: float,
    usage_source: str = "provider",
) -> GatewayAttemptMetrics:
    return GatewayAttemptMetrics(
        correlation=_correlation(task_id),
        request_reservation_id="request-reservation",
        attempt_id=attempt_id,
        attempt_index=0,
        requested_model="coding-default",
        provider="primary",
        model="model",
        adapter_version="adapter-v1",
        usage_source=usage_source,
        settlement_status="settled",
        outcome="completed",
        started_at=1.0,
        finished_at=2.0,
        actual_cost_usd=cost,
    )


def test_runtime_metrics_join_wait_retry_loop_and_lease_state():
    waiting = RuntimeTaskState(
        task_id="task-waiting",
        turn_id="turn-1",
        status=RuntimeTaskStatus.WAITING,
        lease=RuntimeLease(
            lease_id="lease-1",
            task_id="task-waiting",
            owner="worker",
            acquired_at=10.0,
            expires_at=200.0,
        ),
        waiting_since=50.0,
        attempts=2,
    )
    expired = RuntimeTaskState(
        task_id="task-running",
        turn_id="turn-2",
        status=RuntimeTaskStatus.RUNNING,
        lease=RuntimeLease(
            lease_id="lease-2",
            task_id="task-running",
            owner="worker",
            acquired_at=10.0,
            expires_at=90.0,
        ),
        attempts=1,
    )
    events = (
        {
            "event_type": "task_state_transition",
            "payload": {"to_status": "waiting"},
        },
        {
            "event_type": "task_state_transition",
            "payload": {"to_status": "retrying"},
        },
        {"event_type": "LoopPhaseChanged", "payload": {}},
        {"event_type": "ToolCallStarted", "payload": {}},
        {"event_type": "RunStarted", "payload": {}},
    )

    metrics = build_task_runtime_metrics((
        TaskRuntimeObservation(
            correlation=_correlation("task-waiting"),
            state=waiting,
            events=events,
            observed_at=100.0,
        ),
        TaskRuntimeObservation(
            correlation=_correlation("task-running"),
            state=expired,
            observed_at=100.0,
        ),
    ), now=100.0, long_waiting_seconds=30.0)

    assert metrics.tasks_linked == 2
    assert metrics.active_tasks == 1
    assert metrics.waiting_tasks == 1
    assert metrics.active_leases == 1
    assert metrics.expired_leases == 1
    assert metrics.tasks_with_retries == 1
    assert metrics.total_attempts == 3
    assert metrics.waiting_transitions == 1
    assert metrics.retry_transitions == 1
    assert metrics.loop_phase_events == 1
    assert metrics.tool_calls_started == 1
    assert metrics.run_starts == 1
    assert metrics.long_waiting_tasks == 1
    assert metrics.current_wait_seconds_total == 50.0
    assert metrics.metadata["trace_fallback_used"] is False


def test_runtime_observation_rejects_trace_only_identity():
    state = RuntimeTaskState(
        task_id="task-1",
        turn_id="turn-1",
        status=RuntimeTaskStatus.RUNNING,
    )
    with pytest.raises(ValueError, match="task_id"):
        TaskRuntimeObservation(
            correlation=GatewayCorrelation(
                request_id="request-1",
                trace_id="trace-only",
            ),
            state=state,
        )


def test_agent_gateway_exposes_joint_runtime_metrics():
    state = RuntimeTaskState(
        task_id="task-linked",
        turn_id="turn-1",
        status=RuntimeTaskStatus.RETRYING,
        attempts=2,
    )

    class Runtime:
        def inspect(self, task_id):
            assert task_id == "task-linked"
            return state

        def read_events(self, task_id, *, after_sequence=0, limit=1000):
            del task_id, after_sequence, limit
            return ({
                "event_type": "task_state_transition",
                "payload": {"to_status": "retrying"},
            },)

    gateway = AgentGateway(Runtime())
    gateway.register_task_correlation(_correlation("task-linked"))
    metrics = gateway.runtime_metrics(now=10.0, event_limit=1)

    assert metrics.tasks_linked == 1
    assert metrics.retrying_tasks == 1
    assert metrics.retry_transitions == 1
    assert metrics.metadata["join_key"] == "task_id"
    assert metrics.metadata["event_window_limited_tasks"] == 1


def test_task_cost_report_covers_all_components_and_marks_gaps():
    report = build_task_cost_report(
        "task-1",
        model_attempts=(
            _attempt("task-1", attempt_id="attempt-1", cost=0.5),
            _attempt(
                "task-1",
                attempt_id="attempt-unknown",
                cost=99.0,
                usage_source="unknown",
            ),
            _attempt("task-2", attempt_id="attempt-other", cost=10.0),
            _attempt("", attempt_id="attempt-without-task", cost=7.0),
        ),
        component_entries=(
            TaskCostEntry(
                task_id="task-1",
                component=TaskCostComponent.MCP,
                source_id="mcp-call-1",
                cost_usd=0.1,
            ),
            TaskCostEntry(
                task_id="task-1",
                component=TaskCostComponent.TOOL,
                source_id="tool-call-1",
                cost_usd=0.2,
            ),
            TaskCostEntry(
                task_id="task-1",
                component=TaskCostComponent.ENVIRONMENT,
                source_id="environment-1",
                cost_usd=0.3,
            ),
        ),
    )

    assert report.model_cost_usd == 0.5
    assert report.mcp_cost_usd == 0.1
    assert report.tool_cost_usd == 0.2
    assert report.environment_cost_usd == 0.3
    assert report.total_known_cost_usd == 1.1
    assert report.complete is False
    assert TaskCostComponent.MODEL in report.unknown_components
    assert report.unknown_sources == ("attempt-unknown",)
    assert report.metadata["ignored_model_attempts"] == 1
    assert report.metadata["untasked_model_attempts"] == 1
    assert report.metadata["join_key"] == "task_id"
    assert report.metadata["trace_fallback_used"] is False


def test_task_cost_complete_only_when_every_component_is_known():
    report = build_task_cost_report(
        "task-known",
        model_attempts=(
            _attempt("task-known", attempt_id="attempt-1", cost=1.0),
        ),
        component_entries=(
            TaskCostEntry(
                task_id="task-known",
                component=TaskCostComponent.MCP,
                source_id="mcp-1",
            ),
            TaskCostEntry(
                task_id="task-known",
                component=TaskCostComponent.TOOL,
                source_id="tool-1",
            ),
            TaskCostEntry(
                task_id="task-known",
                component=TaskCostComponent.ENVIRONMENT,
                source_id="environment-1",
            ),
        ),
    )
    assert report.complete is True
    assert set(report.covered_components) == set(TaskCostComponent)
