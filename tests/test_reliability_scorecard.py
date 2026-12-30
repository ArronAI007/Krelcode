"""Unified Agent reliability scorecard and dashboard exposure."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from krelcode.contracts.execution_health import (
    AgentReliabilityReport,
    ExecutionEfficiency,
    ExecutionFailure,
    ExecutionHealthReport,
    ExecutionResult,
    ReliabilityGrade,
)
from krelcode.contracts.outcome import OutcomeEvaluationReport
from krelcode.contracts.task_observability import TaskRuntimeMetrics
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.metrics import SLOThresholds
from krelcode.observability.outcomes import build_agent_reliability_report


def _report(
    *,
    total: int = 20,
    success_rate: float = 0.95,
) -> OutcomeEvaluationReport:
    return OutcomeEvaluationReport(
        total=total,
        success_rate=success_rate,
        user_acceptance_rate=0.9,
        rework_rate=0.02,
        error_rate=0.01,
        p95_latency_ms=1500.0,
        average_cost_usd=0.2,
    )


def test_reliability_scorecard_passes_with_sufficient_samples() -> None:
    result = build_agent_reliability_report(_report())
    assert isinstance(result, AgentReliabilityReport)
    assert result.sufficient is True
    assert result.overall_score is not None
    assert result.grade is ReliabilityGrade.EXCELLENT
    assert result.healthy is True
    assert {item.name for item in result.dimensions} == {
        "success", "acceptance", "rework", "error", "latency", "cost",
        "stability",
    }
    outcomes = result.evidence["outcomes"]
    assert isinstance(outcomes, Mapping)
    assert outcomes["total"] == 20


def test_reliability_scorecard_fails_closed_on_insufficient_samples() -> None:
    result = build_agent_reliability_report(
        _report(total=2),
        thresholds=SLOThresholds(min_samples=5),
    )
    assert result.sufficient is False
    assert result.overall_score is None
    assert result.grade is ReliabilityGrade.INSUFFICIENT
    assert result.healthy is False
    assert any(alert.startswith("warning:insufficient_samples")
               for alert in result.alerts)


def test_reliability_scorecard_surfaces_health_and_task_alerts() -> None:
    health = ExecutionHealthReport(
        run_id="run-1",
        trace_id="trace-1",
        result=ExecutionResult(
            runtime_status="failed",
            first_failure=ExecutionFailure(
                span_id="span-1",
                kind="TOOL",
                name="run_command",
                status="failed",
                error_kind="timeout",
            ),
        ),
        efficiency=ExecutionEfficiency(repeated_failure_count=2),
    )
    task_metrics = TaskRuntimeMetrics(
        tasks_linked=3,
        completed_tasks=0,
        failed_tasks=1,
        expired_leases=1,
        long_waiting_tasks=2,
    )
    result = build_agent_reliability_report(
        _report(success_rate=0.7),
        execution_health=health,
        task_metrics=task_metrics,
    )
    assert result.grade is ReliabilityGrade.POOR
    assert result.healthy is False
    assert any(alert.startswith("critical:expired_leases:")
               for alert in result.alerts)
    assert any(alert.startswith("warning:first_failure:")
               for alert in result.alerts)
    assert any(alert.startswith("warning:repeated_failures:")
               for alert in result.alerts)
    metrics = result.evidence["task_metrics"]
    assert isinstance(metrics, Mapping)
    assert metrics["expired_leases"] == 1


def test_dashboard_store_exposes_unified_reliability(tmp_path: Path) -> None:
    store = DashboardStore(
        tmp_path,
        slo_config=None,
    )
    store.record_outcome({
        "trace_id": "a" * 32,
        "task_id": "task-1",
        "status": "success",
        "source": "business_system",
        "task_family": "coding",
        "agent_id": "agent-1",
        "agent_role": "reviewer",
        "provider": "openai",
        "model": "gpt-5",
    })
    payload = store.reliability()
    assert payload["sample_size"] == 1
    assert payload["dimensions"]
    assert "grade" in payload
    assert "evidence" in payload
    assert set(payload["breakdowns"]) == {
        "task_family", "agent_id", "agent_role", "provider", "model",
    }
    task_family = payload["breakdowns"]["task_family"]
    assert isinstance(task_family, list)
    assert task_family[0]["value"] == "coding"
    assert task_family[0]["success_rate"] == 1.0
    provider = payload["breakdowns"]["provider"]
    assert isinstance(provider, list)
    assert provider[0]["value"] == "openai"
    agent_role = payload["breakdowns"]["agent_role"]
    assert isinstance(agent_role, list)
    assert agent_role[0]["value"] == "reviewer"


def test_outcome_dimensions_and_breakdowns_cover_task_agent_provider_model() -> None:
    from krelcode.contracts.outcome import (
        BusinessOutcome,
        OutcomeEvaluationReport as Report,
        OutcomeSource,
        OutcomeStatus,
    )
    from krelcode.observability.outcomes import OutcomeEvaluator

    outcomes = (
        BusinessOutcome(
            outcome_id="o-1",
            trace_id="t-1",
            task_id="task-1",
            status=OutcomeStatus.SUCCESS,
            source=OutcomeSource.BUSINESS_SYSTEM,
            task_family="coding",
            agent_id="agent-1",
            agent_role="reviewer",
            provider="openai",
            model="gpt-5",
        ),
        BusinessOutcome(
            outcome_id="o-2",
            trace_id="t-2",
            task_id="task-2",
            status=OutcomeStatus.FAILED,
            source=OutcomeSource.BUSINESS_SYSTEM,
            task_family="coding",
            agent_id="agent-1",
            agent_role="reviewer",
            provider="openai",
            model="gpt-5",
        ),
        BusinessOutcome(
            outcome_id="o-3",
            trace_id="t-3",
            task_id="task-3",
            status=OutcomeStatus.SUCCESS,
            source=OutcomeSource.BUSINESS_SYSTEM,
            task_family="debug",
            metadata={
                "agent_id": "agent-2",
                "agent_role": "coder",
                "provider": "anthropic",
                "model": "claude",
            },
        ),
    )
    assert outcomes[2].provider == "anthropic"
    assert outcomes[2].agent_id == "agent-2"
    assert outcomes[2].agent_role == "coder"
    restored = BusinessOutcome.from_mapping(outcomes[2].to_dict())
    assert restored.provider == "anthropic"
    assert restored.agent_role == "coder"

    report = OutcomeEvaluator().evaluate(
        outcomes, {}, min_samples=2)
    assert isinstance(report, Report)
    assert set(report.breakdowns) == {
        "task_family", "agent_id", "agent_role", "provider", "model",
    }
    coding = next(
        item for item in report.breakdowns["task_family"]
        if item.value == "coding"
    )
    assert coding.total == 2
    assert coding.success_rate == 0.5
    assert coding.sufficient is True
    debug = next(
        item for item in report.breakdowns["task_family"]
        if item.value == "debug"
    )
    assert debug.total == 1
    assert debug.sufficient is False
    by_provider = {
        item.value: item for item in report.breakdowns["provider"]
    }
    assert set(by_provider) == {"openai", "anthropic"}
    assert by_provider["openai"].success_rate == 0.5
    roles = {item.value for item in report.breakdowns["agent_role"]}
    assert roles == {"reviewer", "coder"}
    payload = report.to_dict()
    assert isinstance(payload["breakdowns"], dict)

    reliability = build_agent_reliability_report(
        report, thresholds=SLOThresholds(min_samples=2))
    assert reliability.breakdowns["provider"]
    serialized = reliability.to_dict()
    providers = serialized["breakdowns"]["provider"]
    assert isinstance(providers, list)
    assert providers


def test_dashboard_store_aggregates_llm_latency_distribution(
    tmp_path: Path,
) -> None:
    import json
    from krelcode.core.layout import WorkspaceLayout
    from krelcode.observability.models import EventEnvelope, RunManifest

    layout = WorkspaceLayout.for_workspace(tmp_path)
    run_dir = layout.observability_runs / "run-latency"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps(RunManifest(
        run_id="run-latency",
        started_at=1.0,
        workspace_root=str(tmp_path),
        code_version="1",
        provider="openai",
        model="gpt-5",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
    ).to_dict()), encoding="utf-8")
    lines = []
    samples = (
        ("openai", "gpt-5", 100.0, 25.0),
        ("openai", "gpt-5", 200.0, 50.0),
        ("openai", "gpt-5", 300.0, 75.0),
        ("anthropic", "claude", 400.0, 100.0),
        ("anthropic", "claude", 500.0, 125.0),
    )
    for index, (provider, model, duration_ms, ttft_ms) in enumerate(samples):
        payload: dict[str, object] = {
            "provider": provider,
            "model": model,
            "ttft_ms": ttft_ms,
        }
        if index == 0:
            payload["started_at"] = 1.0
            payload["finished_at"] = 1.1
        else:
            payload["total_duration_ms"] = duration_ms
        envelope = EventEnvelope(
            run_id="run-latency",
            sequence=index + 1,
            timestamp=1.0 + index,
            kind="model",
            name="llm_attempt_completed",
            payload=payload,
        )
        lines.append(json.dumps(envelope.to_dict()))
    (run_dir / "events.jsonl").write_text(
        "\n".join(lines) + "\n", encoding="utf-8")

    payload = DashboardStore(tmp_path).llm_latency()
    assert payload["total_attempts"] == 5
    assert payload["latency"] == {
        "count": 5,
        "p50_ms": 300.0,
        "p95_ms": 500.0,
        "p99_ms": 500.0,
    }
    assert payload["ttft"] == {
        "count": 5,
        "p50_ms": 75.0,
        "p95_ms": 125.0,
        "p99_ms": 125.0,
    }
    assert payload["latency_p50_ms"] == 300.0
    routes = payload["routes"]
    assert isinstance(routes, list)
    assert len(routes) == 2
    openai = next(item for item in routes if item["provider"] == "openai")
    assert openai["total_attempts"] == 3
    assert openai["latency"]["p50_ms"] == 200.0
