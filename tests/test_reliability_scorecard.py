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
    })
    payload = store.reliability()
    assert payload["sample_size"] == 1
    assert payload["dimensions"]
    assert "grade" in payload
    assert "evidence" in payload
