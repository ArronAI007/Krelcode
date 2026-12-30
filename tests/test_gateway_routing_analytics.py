"""Outcome-linked routing, rework and cache economics metrics."""

from __future__ import annotations

from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics, GatewayStreamMetrics
from krelcode.contracts.gateway_request import GatewayCorrelation
from krelcode.contracts.outcome import (
    BusinessOutcome,
    OutcomeAdmissionStatus,
    OutcomeSource,
    OutcomeStatus,
    OutcomeUseContext,
    UserFeedback,
)
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.scheduling.gateway.llm import LLMGateway


def _attempt(
    task_id: str,
    *,
    attempt_id: str,
    index: int,
    provider: str,
    model: str,
    outcome: str,
    started_at: float,
    duration_ms: float,
    cost_usd: float,
    recovery_action: str = "",
    cache_mode: str = "none",
    cache_read: int = 0,
    cache_creation: int = 0,
    savings: float = 0.0,
    overhead: float = 0.0,
    cache_fallback: bool = False,
) -> GatewayAttemptMetrics:
    return GatewayAttemptMetrics(
        correlation=GatewayCorrelation(
            request_id=f"request-{task_id}-{index}",
            task_id=task_id,
            trace_id=f"trace-{task_id}",
        ),
        request_reservation_id=f"request-reservation-{task_id}",
        attempt_id=attempt_id,
        attempt_index=index,
        requested_model="coding-default",
        provider=provider,
        model=model,
        model_version=f"{model}-v1",
        adapter_version="adapter-v1",
        usage_source="provider",
        outcome=outcome,
        started_at=started_at,
        finished_at=started_at + duration_ms / 1000.0,
        ttft_ms=duration_ms / 4.0,
        total_duration_ms=duration_ms,
        input_tokens=100,
        output_tokens=20,
        attempt_reservation_id=f"attempt-reservation-{attempt_id}",
        settlement_status="settled",
        recovery_action=recovery_action,
        actual_cost_usd=cost_usd,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        cache_requested_mode=(
            "explicit" if cache_mode == "implicit" else cache_mode),
        cache_effective_mode=cache_mode,
        cache_fallback=cache_fallback,
        token_savings_usd=savings,
        creation_overhead_usd=overhead,
        net_token_savings_usd=savings - overhead,
    )


def _stream(
    task_id: str,
    *,
    fallback_count: int,
    outcome: str = "completed",
    attempt_ids: tuple[str, ...] = (),
) -> GatewayStreamMetrics:
    return GatewayStreamMetrics(
        correlation=GatewayCorrelation(
            request_id=f"request-{task_id}",
            task_id=task_id,
            trace_id=f"trace-{task_id}",
        ),
        provider="fallback" if fallback_count else "primary",
        model="fallback-model" if fallback_count else "primary-model",
        outcome=outcome,
        started_at=1.0,
        finished_at=2.0,
        fallback_count=fallback_count,
        attempt_ids=attempt_ids,
    )


def _outcome(
    task_id: str,
    status: OutcomeStatus,
    *,
    accepted: bool = True,
    recorded_at: float = 1.0,
) -> BusinessOutcome:
    return BusinessOutcome(
        trace_id=f"trace-{task_id}",
        task_id=task_id,
        status=status,
        source=OutcomeSource.CI,
        use_context=OutcomeUseContext.COST_ACCEPTANCE,
        admission_status=OutcomeAdmissionStatus.ACCEPTED,
        user_feedback=UserFeedback(accepted=accepted),
        recorded_at=recorded_at,
    )


def test_outcome_cost_route_stability_and_cache_economics() -> None:
    metrics = InMemoryGatewayMetrics()
    metrics.record_attempt(_attempt(
        "task-fallback",
        attempt_id="attempt-primary",
        index=0,
        provider="primary",
        model="primary-model",
        outcome="error",
        started_at=1.0,
        duration_ms=100,
        cost_usd=0.20,
        recovery_action="fallback_target",
    ))
    metrics.record_attempt(_attempt(
        "task-fallback",
        attempt_id="attempt-fallback",
        index=1,
        provider="fallback",
        model="fallback-model",
        outcome="completed",
        started_at=1.1,
        duration_ms=300,
        cost_usd=0.80,
        cache_mode="implicit",
        cache_read=50,
        savings=0.10,
        overhead=0.02,
        cache_fallback=True,
    ))
    metrics.record_attempt(_attempt(
        "task-direct",
        attempt_id="attempt-direct",
        index=0,
        provider="primary",
        model="primary-model",
        outcome="completed",
        started_at=1.2,
        duration_ms=200,
        cost_usd=0.50,
    ))
    metrics.record_attempt(_attempt(
        "task-rework",
        attempt_id="attempt-rework",
        index=0,
        provider="primary",
        model="primary-model",
        outcome="completed",
        started_at=1.3,
        duration_ms=400,
        cost_usd=0.30,
    ))
    metrics.record_stream(_stream(
        "task-fallback",
        fallback_count=1,
        attempt_ids=("attempt-primary", "attempt-fallback"),
    ))
    metrics.record_stream(_stream(
        "task-direct",
        fallback_count=0,
        attempt_ids=("attempt-direct",),
    ))
    metrics.record_stream(_stream(
        "task-rework",
        fallback_count=0,
        attempt_ids=("attempt-rework",),
    ))
    metrics.record_outcome(_outcome(
        "task-fallback", OutcomeStatus.SUCCESS))
    metrics.record_outcome(_outcome(
        "task-direct", OutcomeStatus.SUCCESS))
    metrics.record_outcome(_outcome(
        "task-rework", OutcomeStatus.REWORK, accepted=False))

    report = metrics.routing_analytics()

    assert report.accepted_tasks == 2
    assert report.rework_tasks == 1
    assert report.gateway_cost_usd == 1.8
    assert report.cost_per_accepted_task_usd == 0.75
    assert report.model_switch_rate == 1 / 3
    assert report.attempt_route_switch_rate == 1.0
    assert report.fallback_request_success_rate == 1.0
    assert report.fallback_task_acceptance_rate == 1.0
    assert report.task_rework_rate == 1 / 3

    fallback_route = next(
        item for item in report.routes if item.provider == "fallback")
    assert fallback_route.cost_per_accepted_task_usd == 0.8
    assert fallback_route.p95_latency_ms == 500
    assert fallback_route.p99_latency_ms == 500

    implicit = next(
        item for item in report.cache_modes
        if item.effective_mode == "implicit")
    assert implicit.hit_attempts == 1
    assert implicit.accepted_tasks == 1
    assert implicit.accepted_task_rate == 1.0
    assert implicit.net_token_savings_usd == 0.08
    assert implicit.negotiation_fallback_rate == 1.0

    summary = metrics.summary()
    assert summary["cost_per_accepted_task_usd"] == 0.75
    assert summary["routing_stability"]["accepted_tasks"] == 2


def test_latest_outcome_controls_acceptance_while_rework_remains_visible() -> None:
    metrics = InMemoryGatewayMetrics()
    metrics.record_attempt(_attempt(
        "task-revised",
        attempt_id="attempt-revised",
        index=0,
        provider="primary",
        model="primary-model",
        outcome="completed",
        started_at=1.0,
        duration_ms=150,
        cost_usd=0.25,
        cache_mode="explicit",
        cache_read=40,
        savings=0.08,
    ))
    metrics.record_outcome(_outcome(
        "task-revised",
        OutcomeStatus.REWORK,
        accepted=False,
        recorded_at=2.0,
    ))
    metrics.record_outcome(_outcome(
        "task-revised",
        OutcomeStatus.SUCCESS,
        accepted=True,
        recorded_at=3.0,
    ))

    report = metrics.routing_analytics()

    assert report.accepted_tasks == 1
    assert report.rework_tasks == 1
    assert report.task_rework_rate == 1.0
    assert report.cache_modes[0].accepted_task_rate == 1.0
    assert report.cache_modes[0].rework_rate == 1.0
    assert report.cache_modes[0].cost_per_accepted_task_usd == 0.25


def test_same_task_id_shared_across_attempts() -> None:
    metrics = InMemoryGatewayMetrics()
    metrics.record_attempt(_attempt(
        "shared-task",
        attempt_id="attempt-a",
        index=0,
        provider="primary",
        model="primary-model",
        outcome="completed",
        started_at=1.0,
        duration_ms=100,
        cost_usd=0.10,
    ))
    metrics.record_attempt(_attempt(
        "shared-task",
        attempt_id="attempt-b",
        index=0,
        provider="primary",
        model="primary-model",
        outcome="completed",
        started_at=1.1,
        duration_ms=100,
        cost_usd=0.90,
    ))
    metrics.record_outcome(_outcome(
        "shared-task",
        OutcomeStatus.SUCCESS,
    ))

    report = metrics.routing_analytics()

    assert report.tasks_with_gateway_attempts == 1
    assert report.tasks_with_outcomes == 1
    assert report.accepted_tasks == 1
    assert report.gateway_cost_usd == 1.0
    assert report.cost_per_accepted_task_usd == 1.0


def test_cache_creation_cost_can_make_net_savings_negative() -> None:
    metrics = InMemoryGatewayMetrics()
    metrics.record_attempt(_attempt(
        "task-cache-write",
        attempt_id="attempt-cache-write",
        index=0,
        provider="primary",
        model="primary-model",
        outcome="completed",
        started_at=1.0,
        duration_ms=100,
        cost_usd=0.30,
        cache_mode="explicit",
        cache_creation=200,
        overhead=0.12,
    ))
    metrics.record_outcome(_outcome(
        "task-cache-write", OutcomeStatus.SUCCESS))

    cache = metrics.routing_analytics().cache_modes[0]

    assert cache.net_token_savings_usd == -0.12
    assert cache.accepted_task_rate == 1.0
    assert cache.cost_per_accepted_task_usd == 0.3


def test_gateway_records_outcome_through_metrics_port() -> None:
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway({"primary": object()}, metrics=metrics)
    outcome = _outcome("recorded-task", OutcomeStatus.SUCCESS)

    gateway.record_outcome(outcome)

    assert metrics.outcomes == [outcome]


def test_trace_only_records_are_diagnostic_not_task_metrics() -> None:
    metrics = InMemoryGatewayMetrics()
    metrics.record_attempt(GatewayAttemptMetrics(
        correlation=GatewayCorrelation(
            request_id="trace-only-request",
            trace_id="shared-trace",
        ),
        request_reservation_id="request-reservation",
        attempt_id="trace-only-attempt",
        attempt_index=0,
        requested_model="coding-default",
        provider="primary",
        model="primary-model",
        adapter_version="adapter-v1",
        usage_source="provider",
        outcome="completed",
        started_at=1.0,
        finished_at=2.0,
        actual_cost_usd=0.5,
    ))
    metrics.record_stream(GatewayStreamMetrics(
        correlation=GatewayCorrelation(
            request_id="trace-only-stream",
            trace_id="shared-trace",
        ),
        provider="primary",
        model="primary-model",
        outcome="completed",
        started_at=1.0,
        finished_at=2.0,
    ))
    metrics.record_outcome(BusinessOutcome(
        trace_id="shared-trace",
        task_id="",
        status=OutcomeStatus.SUCCESS,
        source=OutcomeSource.CI,
        user_feedback=UserFeedback(accepted=True),
    ))

    report = metrics.routing_analytics()

    assert report.tasks_with_gateway_attempts == 0
    assert report.tasks_with_outcomes == 0
    assert report.accepted_tasks == 0
    assert report.cost_per_accepted_task_usd is None
    assert report.metadata["task_join"] == "authoritative_task_id_only"
    assert report.metadata["trace_only_attempts_diagnostic"] == 1
    assert report.metadata["trace_only_outcomes_diagnostic"] == 1
    assert report.metadata["trace_only_stream_records_diagnostic"] == 1


def test_llm_call_latency_distribution_reports_p50_p95_p99() -> None:
    metrics = InMemoryGatewayMetrics()
    for index, duration_ms in enumerate((100.0, 200.0, 300.0, 400.0, 500.0)):
        metrics.record_attempt(_attempt(
            f"latency-{index}",
            attempt_id=f"attempt-latency-{index}",
            index=index,
            provider="primary",
            model="primary-model",
            outcome="completed",
            started_at=1.0 + index,
            duration_ms=duration_ms,
            cost_usd=0.01,
        ))

    route = metrics.routing_analytics().routes[0]
    assert route.to_dict()["p50_latency_ms"] is not None
    assert route.p50_latency_ms is not None
    assert route.p95_latency_ms is not None
    assert route.p99_latency_ms is not None
    assert route.p50_latency_ms <= route.p95_latency_ms <= route.p99_latency_ms
    assert route.p50_ttft_ms is not None
    assert route.p95_ttft_ms is not None
    assert route.p99_ttft_ms is not None

    summary = metrics.summary()
    distribution = summary["attempt_latency_distribution"]
    assert distribution == {
        "count": 5,
        "p50_ms": 300.0,
        "p95_ms": 500.0,
        "p99_ms": 500.0,
    }
    assert summary["latency_p50_ms"] == 300.0
    assert summary["latency_p95_ms"] == 500.0
    assert summary["latency_p99_ms"] == 500.0
    ttft = summary["attempt_ttft_distribution"]
    assert ttft == {
        "count": 5,
        "p50_ms": 75.0,
        "p95_ms": 125.0,
        "p99_ms": 125.0,
    }
    assert summary["ttft_p50_ms"] == 75.0
    assert summary["ttft_p95_ms"] == 125.0
    assert summary["ttft_p99_ms"] == 125.0


def test_llm_call_latency_distribution_empty_has_no_percentiles() -> None:
    summary = InMemoryGatewayMetrics().summary()
    assert summary["attempt_latency_distribution"] == {
        "count": 0,
        "p50_ms": None,
        "p95_ms": None,
        "p99_ms": None,
    }
    assert summary["latency_p50_ms"] is None
    assert summary["latency_p99_ms"] is None
