"""Join gateway attempts and cache usage to accepted task outcomes."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence

from ..contracts.gateway import (
    GatewayAttemptMetrics,
    GatewayStreamMetrics,
)
from ..contracts.gateway_analytics import (
    GatewayCacheAnalytics,
    GatewayRouteAnalytics,
    GatewayRoutingAnalytics,
)
from ..contracts.observability_metrics import HistogramSnapshot
from ..contracts.outcome import BusinessOutcome, OutcomeStatus


def build_routing_analytics(
    attempts: Sequence[GatewayAttemptMetrics],
    records: Sequence[GatewayStreamMetrics],
    outcomes: Sequence[BusinessOutcome],
    *,
    route_histograms: Mapping[
        str, Mapping[str, HistogramSnapshot]
    ] | None = None,
) -> GatewayRoutingAnalytics:
    outcomes_by_task: dict[str, list[BusinessOutcome]] = defaultdict(list)
    trace_only_outcomes = 0
    for outcome in outcomes:
        task_id = _outcome_task_key(outcome)
        if task_id:
            outcomes_by_task[task_id].append(outcome)
        elif outcome.trace_id:
            trace_only_outcomes += 1
    latest = {
        task_id: max(items, key=lambda item: (
            item.recorded_at, item.outcome_id))
        for task_id, items in outcomes_by_task.items()
        if task_id
    }
    accepted_tasks = {
        task_id for task_id, outcome in latest.items()
        if _accepted(outcome)
    }
    rework_tasks = {
        task_id for task_id, items in outcomes_by_task.items()
        if (
            len(items) > 1
            or any(
                outcome.status is OutcomeStatus.REWORK
                or (
                    outcome.user_feedback is not None
                    and not outcome.user_feedback.accepted
                )
                for outcome in items
            )
        )
    }

    attempts_by_task: dict[str, list[GatewayAttemptMetrics]] = defaultdict(list)
    unlinked_attempts = 0
    trace_only_attempts = 0
    for attempt in attempts:
        task_id = _attempt_task_key(attempt)
        if task_id:
            attempts_by_task[task_id].append(attempt)
        else:
            unlinked_attempts += 1
            if attempt.correlation.trace_id:
                trace_only_attempts += 1

    model_switch_tasks = sum(
        1 for items in attempts_by_task.values()
        if len({_model_route_key(item) for item in items}) > 1
    )
    transitions = 0
    route_switches = 0
    for items in attempts_by_task.values():
        ordered = sorted(items, key=lambda item: (
            item.started_at, item.attempt_index))
        keys = [_route_key(item) for item in ordered]
        transitions += max(0, len(keys) - 1)
        route_switches += sum(
            1 for left, right in zip(keys, keys[1:]) if left != right)

    fallback_requests = [
        item for item in records if item.fallback_count > 0
    ]
    fallback_successes = sum(
        1 for item in fallback_requests if item.outcome == "completed")
    fallback_task_ids = {
        _record_task_key(item) for item in fallback_requests
        if _record_task_key(item)
    }
    trace_only_records = sum(
        1 for item in records
        if not item.correlation.task_id and item.correlation.trace_id
    )
    fallback_accepted = len(fallback_task_ids & accepted_tasks)

    total_cost = sum(item.actual_cost_usd for item in attempts)
    accepted_cost = sum(
        item.actual_cost_usd for item in attempts
        if _attempt_task_key(item) in accepted_tasks
    )
    routes = _route_analytics(
        attempts, accepted_tasks, route_histograms or {})
    cache_modes = _cache_analytics(
        attempts, latest, accepted_tasks, rework_tasks)

    return GatewayRoutingAnalytics(
        tasks_with_gateway_attempts=len(attempts_by_task),
        tasks_with_outcomes=len(latest),
        accepted_tasks=len(accepted_tasks),
        rework_tasks=len(rework_tasks),
        fallback_requests=len(fallback_requests),
        fallback_request_successes=fallback_successes,
        fallback_request_success_rate=_rate(
            fallback_successes, len(fallback_requests)),
        fallback_tasks=len(fallback_task_ids),
        fallback_accepted_tasks=fallback_accepted,
        fallback_task_acceptance_rate=_rate(
            fallback_accepted, len(fallback_task_ids)),
        model_switch_rate=_rate(
            model_switch_tasks, len(attempts_by_task)),
        attempt_route_switch_rate=_rate(route_switches, transitions),
        task_rework_rate=_rate(len(rework_tasks), len(latest)),
        gateway_cost_usd=round(total_cost, 9),
        accepted_task_cost_usd=round(accepted_cost, 9),
        cost_per_accepted_task_usd=_per_task_cost(
            accepted_cost, len(accepted_tasks)),
        routes=routes,
        cache_modes=cache_modes,
        metadata={
            "scope": "gateway_model_attempts",
            "task_join": "authoritative_task_id_only",
            "accepted_definition": (
                "latest BusinessOutcome is success and explicit user "
                "feedback, when present, is accepted"
            ),
            "rework_definition": (
                "multiple outcome revisions, any rework status, or rejected "
                "user feedback"
            ),
            "cache_correctness": (
                "outcome association, not causal attribution"
            ),
            "linked_attempts": len(attempts) - unlinked_attempts,
            "unlinked_attempts": unlinked_attempts,
            "trace_only_attempts_diagnostic": trace_only_attempts,
            "trace_only_outcomes_diagnostic": trace_only_outcomes,
            "trace_only_stream_records_diagnostic": trace_only_records,
            "trace_fallback_used": False,
            "attempt_tasks_without_outcomes": len(
                set(attempts_by_task) - set(latest)),
            "outcome_tasks_without_attempts": len(
                set(latest) - set(attempts_by_task)),
            "accepted_tasks_without_gateway_attempts": len(
                accepted_tasks - set(attempts_by_task)),
            "percentile_source": (
                "bounded_histogram"
                if route_histograms else
                "bounded_in_memory_sample"),
        },
    )


def _route_analytics(
    attempts: Sequence[GatewayAttemptMetrics],
    accepted_tasks: set[str],
    route_histograms: Mapping[
        str, Mapping[str, HistogramSnapshot]
    ],
) -> tuple[GatewayRouteAnalytics, ...]:
    groups: dict[str, list[GatewayAttemptMetrics]] = defaultdict(list)
    for attempt in attempts:
        groups[_route_key(attempt)].append(attempt)
    output: list[GatewayRouteAnalytics] = []
    for route_id, items in sorted(groups.items()):
        accepted_task_ids = {
            _attempt_task_key(item) for item in items
            if _attempt_task_key(item) in accepted_tasks
        }
        accepted_cost = sum(
            item.actual_cost_usd for item in items
            if _attempt_task_key(item) in accepted_tasks
        )
        latencies = [
            item.total_duration_ms for item in items
            if item.outcome == "completed"
        ]
        ttfts = [
            item.ttft_ms for item in items
            if item.outcome == "completed" and item.ttft_ms is not None
        ]
        sample = items[0]
        histograms = route_histograms.get(route_id, {})
        output.append(GatewayRouteAnalytics(
            route_id=route_id,
            provider=sample.provider,
            model=sample.model,
            model_version=sample.model_version,
            endpoint_id=sample.endpoint_id,
            attempts=len(items),
            completed_attempts=sum(
                1 for item in items if item.outcome == "completed"),
            failed_attempts=sum(
                1 for item in items if item.outcome != "completed"),
            accepted_tasks=len(accepted_task_ids),
            gateway_cost_usd=round(sum(
                item.actual_cost_usd for item in items), 9),
            accepted_task_cost_usd=round(accepted_cost, 9),
            cost_per_accepted_task_usd=_per_task_cost(
                accepted_cost, len(accepted_task_ids)),
            p95_latency_ms=_histogram_quantile(
                histograms.get("latency"), 0.95,
                fallback=_percentile(latencies, 0.95)),
            p99_latency_ms=_histogram_quantile(
                histograms.get("latency"), 0.99,
                fallback=_percentile(latencies, 0.99)),
            p95_ttft_ms=_histogram_quantile(
                histograms.get("ttft"), 0.95,
                fallback=_percentile(ttfts, 0.95)),
            p99_ttft_ms=_histogram_quantile(
                histograms.get("ttft"), 0.99,
                fallback=_percentile(ttfts, 0.99)),
        ))
    return tuple(output)


def _cache_analytics(
    attempts: Sequence[GatewayAttemptMetrics],
    latest: Mapping[str, BusinessOutcome],
    accepted_tasks: set[str],
    rework_tasks: set[str],
) -> tuple[GatewayCacheAnalytics, ...]:
    groups: dict[str, list[GatewayAttemptMetrics]] = defaultdict(list)
    for attempt in attempts:
        groups[attempt.cache_effective_mode or "unknown"].append(attempt)
    output: list[GatewayCacheAnalytics] = []
    for mode, items in sorted(groups.items()):
        task_ids = {
            _attempt_task_key(item) for item in items
            if _attempt_task_key(item) in latest
        }
        mode_accepted = task_ids & accepted_tasks
        mode_rework = task_ids & rework_tasks
        accepted_cost = sum(
            item.actual_cost_usd for item in items
            if _attempt_task_key(item) in mode_accepted
        )
        hits = sum(1 for item in items if item.cache_read_tokens > 0)
        negotiation_fallbacks = sum(
            1 for item in items if item.cache_fallback)
        output.append(GatewayCacheAnalytics(
            effective_mode=mode,
            attempts=len(items),
            hit_attempts=hits,
            negotiation_fallback_attempts=negotiation_fallbacks,
            negotiation_fallback_rate=_rate(
                negotiation_fallbacks, len(items)),
            cache_read_tokens=sum(
                item.cache_read_tokens for item in items),
            cache_creation_tokens=sum(
                item.cache_creation_tokens for item in items),
            token_savings_usd=round(sum(
                item.token_savings_usd for item in items), 9),
            creation_overhead_usd=round(sum(
                item.creation_overhead_usd for item in items), 9),
            net_token_savings_usd=round(sum(
                item.net_token_savings_usd for item in items), 9),
            tasks_with_outcomes=len(task_ids),
            accepted_tasks=len(mode_accepted),
            rework_tasks=len(mode_rework),
            accepted_task_rate=_rate(
                len(mode_accepted), len(task_ids)),
            rework_rate=_rate(len(mode_rework), len(task_ids)),
            gateway_cost_usd=round(sum(
                item.actual_cost_usd for item in items), 9),
            accepted_task_cost_usd=round(accepted_cost, 9),
            cost_per_accepted_task_usd=_per_task_cost(
                accepted_cost, len(mode_accepted)),
        ))
    return tuple(output)


def _accepted(outcome: BusinessOutcome) -> bool:
    return (
        outcome.status is OutcomeStatus.SUCCESS
        and (
            outcome.user_feedback is None
            or outcome.user_feedback.accepted
        )
    )


def _attempt_task_key(attempt: GatewayAttemptMetrics) -> str:
    task = attempt.correlation.task_id
    tenant = attempt.correlation.tenant_id or "local"
    return f"{tenant}\0{task}" if task else ""


def _record_task_key(record: GatewayStreamMetrics) -> str:
    task = record.correlation.task_id
    tenant = record.correlation.tenant_id or "local"
    return f"{tenant}\0{task}" if task else ""


def _outcome_task_key(outcome: BusinessOutcome) -> str:
    task = outcome.task_id
    tenant = outcome.tenant_id or "local"
    return f"{tenant}\0{task}" if task else ""


def _model_route_key(attempt: GatewayAttemptMetrics) -> str:
    version = attempt.model_version or attempt.model
    return f"{attempt.provider}/{version}"


def _route_key(attempt: GatewayAttemptMetrics) -> str:
    model = _model_route_key(attempt)
    return (
        f"{model}@{attempt.endpoint_id}"
        if attempt.endpoint_id else model
    )


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _per_task_cost(total: float, tasks: int) -> float | None:
    return round(total / tasks, 9) if tasks else None


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(
        len(ordered) - 1,
        max(0, math.ceil(fraction * len(ordered)) - 1),
    )
    return round(ordered[index], 3)


def _histogram_quantile(
    snapshot: HistogramSnapshot | None,
    fraction: float,
    *,
    fallback: float | None,
) -> float | None:
    if snapshot is None:
        return fallback
    return snapshot.quantile(fraction)


__all__ = ["build_routing_analytics"]
