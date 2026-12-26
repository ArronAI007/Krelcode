"""Trace causality, production outcomes, SLOs and trace replay."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

from krelcode.scheduling.benchmarks.trace_replay import ProductionTraceReplayAdapter, ReplayTrace
from krelcode.contracts.application import RiskLevel
from krelcode.contracts.change_admission import (
    ChangeCandidate,
    ChangeType,
    EvaluationCheck,
    EvaluationReport,
)
from krelcode.contracts.delegation import DelegationParentContext
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.contracts.outcome import (
    BusinessOutcome,
    FeedbackSentiment,
    OutcomeSource,
    OutcomeStatus,
    UserFeedback,
)
from krelcode.contracts.remote_agent import RemoteTaskBinding
from krelcode.contracts.trace import TraceContext
from krelcode.core.events import AcceptanceEvaluated, ApprovalRequested, ArtifactLifecycleChanged, LLMResponseReceived, RunFailed, RunFinished, RunStarted, ToolCallCompleted, ToolCallStarted
from krelcode.core.context_events import ContextManifestCreated
from krelcode.core.messages import Message, ToolCall
from krelcode.core.redact import SecretRedactor
from krelcode.observability.metrics import SLOMonitor, SLOThresholds
from krelcode.observability.journal import ObservabilitySink
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.outcomes import OutcomeEvaluator, OutcomeStore
from krelcode.observability.projection import EventProjector
from krelcode.observability.retention import TraceRetentionPolicy
from krelcode.interfaces.webui.store import DashboardStore


def envelope(
    *,
    trace_id: str,
    name: str,
    sequence: int,
    timestamp: float,
    payload: dict[str, object] | None = None,
    kind: str = "event",
) -> EventEnvelope:
    trace = TraceContext.new_root(seed=trace_id)
    return EventEnvelope(
        run_id=f"run-{trace_id[-6:]}",
        sequence=sequence,
        timestamp=timestamp,
        kind=kind,
        name=name,
        payload=payload or {},
        trace_id=trace_id,
        traceparent=trace.traceparent,
        span_id=trace.span_id,
    )


def test_trace_context_roundtrip_and_run_manifest_identity() -> None:
    root = TraceContext.new_root(seed="trace-seed")
    child = root.child()
    parsed = TraceContext.from_traceparent(
        child.traceparent, trace_state={"tenant": "a"})
    manifest = RunManifest(
        run_id="run-1",
        started_at=1.0,
        workspace_root="/tmp",
        code_version="1",
        provider="mock",
        model="mock",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
    )

    assert parsed.trace_id == root.trace_id
    assert parsed.span_id == child.span_id
    assert manifest.trace_id
    assert manifest.traceparent.startswith(f"00-{manifest.trace_id}-")


def test_event_projector_builds_explicit_causal_chain() -> None:
    projector = EventProjector("run-1", SecretRedactor())
    context = projector.project(ContextManifestCreated({
        "model_call_id": "model-call-1",
        "digest": "manifest-digest-1",
    }), 1)
    response = projector.project(
        LLMResponseReceived(Message.assistant("answer")), 2)
    tool_started = projector.project(ToolCallStarted(
        ToolCall("tool-1", "read_file", {"path": "README.md"})), 3)
    projector.project(ToolCallCompleted(
        ToolCall("tool-1", "read_file", {"path": "README.md"}),
        "content",
        False,
    ), 4)
    approval = projector.project(ApprovalRequested(
        ToolCall("tool-1", "read_file", {}),
        "approval",
        request_id="approval-1",
    ), 5)
    artifact = projector.project(ArtifactLifecycleChanged(
        artifact_id="artifact-1",
        status="ready",
        action_id="tool-1",
    ), 6)
    verifier = projector.project(AcceptanceEvaluated({
        "verifier_id": "verifier-1",
        "passed": True,
    }), 7)

    assert context.trace_id == response.trace_id == tool_started.trace_id
    assert tool_started.parent_event_id == response.event_id
    assert tool_started.model_call_id == "model-call-1"
    assert tool_started.context_manifest_id == "manifest-digest-1"
    assert tool_started.action_id == "tool-1"
    assert approval.approval_id == "approval-1"
    assert artifact.artifact_id == "artifact-1"
    assert artifact.action_id == "tool-1"
    assert verifier.verifier_id == "verifier-1"


def test_tail_retention_keeps_error_trace_and_buffered_context() -> None:
    policy = TraceRetentionPolicy(sample_rate=0.0)
    trace_id = "a" * 32
    first = policy.process(envelope(
        trace_id=trace_id,
        name="run_started",
        sequence=1,
        timestamp=1.0,
        payload={"input": "task"},
    ))
    tool = policy.process(envelope(
        trace_id=trace_id,
        name="tool_call_started",
        sequence=2,
        timestamp=2.0,
        payload={"tool_call": {"name": "run_command"}},
    ))
    failure = policy.process(envelope(
        trace_id=trace_id,
        name="run_failed",
        sequence=3,
        timestamp=3.0,
        payload={"risk": {"level": "high"}},
        kind="error",
    ))

    assert first.buffered
    assert tool.buffered
    assert failure.retained
    assert [item.name for item in failure.events] == [
        "run_started", "tool_call_started", "run_failed"]
    assert policy.retained(trace_id)


def test_observability_sink_applies_tail_retention(tmp_path: Path) -> None:
    manifest = RunManifest(
        run_id="run-retention",
        started_at=1.0,
        workspace_root=str(tmp_path),
        code_version="1",
        provider="mock",
        model="mock",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
    )
    sink = ObservabilitySink(
        tmp_path,
        manifest,
        SecretRedactor(),
        retention_policy=TraceRetentionPolicy(sample_rate=0.0),
    )

    async def scenario() -> None:
        await sink.start()
        await sink.submit(RunStarted(
            "task",
            turn_id="turn-1",
            session_id="session-1",
            task_id="task-1",
        ))
        await sink.submit(ToolCallStarted(
            ToolCall("tool-1", "run_command", {"command": "true"})))
        await sink.submit(RunFailed(
            reason="failed",
            termination="failed",
            turn_id="turn-1",
        ))
        await sink.flush()
        await sink.close()

    asyncio.run(scenario())
    rows = [
        json.loads(line)
        for line in sink.events_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    assert [item["name"] for item in rows] == [
        "run_started", "tool_call_started", "run_failed"]
    assert all(item["trace_id"] for item in rows)


def test_outcome_store_and_evaluator_link_business_feedback(
    tmp_path: Path,
) -> None:
    store = OutcomeStore(tmp_path)
    success = store.record(BusinessOutcome(
        trace_id="a" * 32,
        task_id="task-1",
        status=OutcomeStatus.SUCCESS,
        source=OutcomeSource.USER,
        agent_release_id="release-1",
        model="mock",
        tenant_id="tenant-1",
        user_feedback=UserFeedback(
            accepted=True,
            rating=5,
            sentiment=FeedbackSentiment.POSITIVE,
            comment="fixed",
        ),
    ))
    failure = store.record(BusinessOutcome(
        trace_id="b" * 32,
        task_id="task-2",
        status=OutcomeStatus.REWORK,
        source=OutcomeSource.TICKET,
        agent_release_id="release-1",
        model="mock",
        tenant_id="tenant-1",
        user_feedback=UserFeedback(accepted=False, rating=2),
    ))
    events = {
        success.trace_id: (
            envelope(
                trace_id=success.trace_id,
                name="run_started",
                sequence=1,
                timestamp=10.0,
            ),
            envelope(
                trace_id=success.trace_id,
                name="usage_updated",
                sequence=2,
                timestamp=11.0,
                payload={"usage": {"cost_usd": 0.2}},
            ),
            envelope(
                trace_id=success.trace_id,
                name="run_finished",
                sequence=3,
                timestamp=12.0,
            ),
        ),
        failure.trace_id: (
            envelope(
                trace_id=failure.trace_id,
                name="run_started",
                sequence=1,
                timestamp=20.0,
            ),
            envelope(
                trace_id=failure.trace_id,
                name="run_failed",
                sequence=2,
                timestamp=23.0,
                kind="error",
            ),
        ),
    }
    report = OutcomeEvaluator().evaluate(store.list(), events)
    admission_evaluation = OutcomeEvaluator().evaluation_report(
        "candidate-1",
        report,
        min_success_rate=0.5,
        min_user_acceptance_rate=0.5,
        max_rework_rate=0.5,
        max_error_rate=0.5,
    )

    assert report.total == 2
    assert report.success_rate == 0.5
    assert report.user_acceptance_rate == 0.5
    assert report.rework_rate == 0.5
    assert report.error_rate == 0.5
    assert report.p95_latency_ms == 3000.0
    assert report.cohorts[0].key.startswith("release=release-1")
    assert admission_evaluation.metadata["source"] == "production_outcomes"
    if __import__("os").name == "posix":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_business_outcome_records_release_and_canary_assignment() -> None:
    outcome = BusinessOutcome(
        trace_id="a" * 32,
        task_id="task-release",
        status=OutcomeStatus.SUCCESS,
        source=OutcomeSource.USER,
        agent_release_id="runtime-release-1",
        release_batch_id="batch-canary",
        release_stage="canary",
        routing_rule_id="model-route-v2",
        routing_plan_id="coding-default",
        routing_plan_version="3",
        route_decision_id="route-abc",
        route_epoch_id="epoch-abc",
        task_family="repo:bug_fix",
        release_assignment_digest="assignment-digest",
        release_assignment_source="authenticated_task_id",
        model="mock",
        tenant_id="tenant-1",
    )
    restored = BusinessOutcome.from_mapping(outcome.to_dict())

    assert restored.release_batch_id == "batch-canary"
    assert restored.release_stage == "canary"
    assert restored.routing_rule_id == "model-route-v2"
    assert restored.routing_plan_id == "coding-default"
    assert restored.routing_plan_version == "3"
    assert restored.route_decision_id == "route-abc"
    assert restored.route_epoch_id == "epoch-abc"
    assert restored.task_family == "repo:bug_fix"
    assert restored.release_assignment_digest == "assignment-digest"
    assert restored.release_assignment_source == "authenticated_task_id"


def test_slo_monitor_emits_actionable_alerts(tmp_path: Path) -> None:
    outcome = BusinessOutcome(
        trace_id="a" * 32,
        task_id="task-1",
        status=OutcomeStatus.REWORK,
        source=OutcomeSource.INCIDENT,
        user_feedback=UserFeedback(accepted=False),
    )
    events = {
        outcome.trace_id: (
            envelope(
                trace_id=outcome.trace_id,
                name="run_started",
                sequence=1,
                timestamp=1.0,
            ),
            envelope(
                trace_id=outcome.trace_id,
                name="run_failed",
                sequence=2,
                timestamp=10.0,
                kind="error",
            ),
        ),
    }
    report = OutcomeEvaluator().evaluate([outcome], events)
    snapshot = SLOMonitor(SLOThresholds(
        min_samples=2,
        min_success_rate=0.9,
        min_user_acceptance_rate=0.9,
        max_rework_rate=0.0,
        max_error_rate=0.0,
    )).evaluate(report)

    assert not snapshot.healthy
    assert {alert.code for alert in snapshot.alerts} >= {
        "insufficient_samples",
        "slo_success_rate_below",
        "slo_user_acceptance_rate_below",
        "slo_rework_rate_exceeded",
        "slo_error_rate_exceeded",
    }


def test_dashboard_store_exposes_outcomes_and_slo(tmp_path: Path) -> None:
    store = DashboardStore(tmp_path)
    outcome = store.record_outcome({
        "trace_id": "a" * 32,
        "task_id": "task-1",
        "status": "success",
        "source": "user",
        "user_feedback": {
            "accepted": True,
            "rating": 5,
            "sentiment": "positive",
        },
        "agent_release_id": "release-1",
        "model": "mock",
        "tenant_id": "tenant-1",
    })
    snapshot = store.slo()

    assert outcome.status is OutcomeStatus.SUCCESS
    assert len(store.outcomes()) == 1
    assert snapshot["total"] == 1
    assert snapshot["metrics"]["success_rate"] == 1.0


def test_trace_replay_compares_original_and_candidate() -> None:
    events = (
        envelope(
            trace_id="a" * 32,
            name="run_started",
            sequence=1,
            timestamp=1.0,
            payload={"input": "fix bug", "application": {"goal": "fix bug"}},
        ),
        envelope(
            trace_id="a" * 32,
            name="tool_call_started",
            sequence=2,
            timestamp=2.0,
            payload={"tool_call": {"name": "edit_file"}},
        ),
        envelope(
            trace_id="a" * 32,
            name="run_finished",
            sequence=3,
            timestamp=3.0,
        ),
    )
    trace = ReplayTrace.from_events(events)

    class Harness:
        async def evaluate(self, fixture, candidate):
            del fixture, candidate
            return EvaluationReport.from_checks(
                "candidate-1",
                [EvaluationCheck(
                    name="task_success",
                    passed=True,
                    score=1.0,
                    threshold=1.0,
                )],
                metadata={"facts": {
                    "tool_count": 2,
                    "artifact_count": 1,
                    "error_count": 0,
                }},
            )

    candidate = ChangeCandidate(
        change_type=ChangeType.PROMPT,
        target="agent",
        before={"v": 1},
        after={"v": 2},
        risk=RiskLevel.LOW,
    )
    report = asyncio.run(ProductionTraceReplayAdapter(
        harness=Harness(), candidate=candidate).replay_trace(trace))

    assert report.evaluated
    assert report.passed
    assert report.delta["tool_count"] == 1.0
    assert report.delta["artifact_count"] == 1.0


def test_gateway_and_remote_binding_propagate_traceparent() -> None:
    trace = TraceContext.new_root(seed="gateway")
    context = GatewayContext(
        request_id="request-1",
        traceparent=trace.traceparent,
        trace_state={"vendor": "v"},
    )
    binding = RemoteTaskBinding(
        local_task_id="local-1",
        remote_task_id="remote-1",
        agent_id="agent-1",
        trace_id=context.trace_id,
        traceparent=context.traceparent,
        trace_state=dict(context.trace_state),
    )
    restored = RemoteTaskBinding.from_mapping(binding.to_dict())
    parent = DelegationParentContext(
        parent_task_id="task-1",
        trace_id=context.trace_id,
        traceparent=context.traceparent,
        trace_state=dict(context.trace_state),
    ).to_dict()

    assert context.trace_id == trace.trace_id
    assert restored.traceparent == trace.traceparent
    assert restored.trace_state["vendor"] == "v"
    assert parent["traceparent"] == trace.traceparent
