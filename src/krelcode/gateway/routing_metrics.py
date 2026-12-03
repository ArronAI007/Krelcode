"""Join gateway attempts and cache usage to accepted task outcomes."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import TypedDict

from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics, GatewayStreamMetrics
from ..contracts.gateway_analytics import (
    GatewayCacheAnalytics,
    GatewayRouteAnalytics,
    GatewayRoutingAnalytics,
    GatewayTaskFamilyRoutingAnalytics,
)
from ..contracts.gateway_routing_policy import (
    ModelRouteTier,
    StepRoutingOutcome,
)
from ..contracts.observability_metrics import HistogramSnapshot
from ..contracts.outcome import BusinessOutcome, OutcomeStatus


class _TurnAnalytics(TypedDict):
    turn_model_switch_rate: float | None
    cache_epoch_changes_per_turn: float | None
    switch_reason_distribution: dict[str, int]


class _StepAnalytics(TypedDict):
    step_score_coverage: float | None
    economy_step_acceptance_rate: float | None
    return_to_premium_rate: float | None
    switch_induced_rework_rate: float | None
    cost_per_accepted_step_usd: float | None
    cheap_model_false_acceptance_rate: float | None
    escalation_recall_rate: float | None
    metadata: dict[str, int]


def build_routing_analytics(
    attempts: Sequence[GatewayAttemptMetrics],
    records: Sequence[GatewayStreamMetrics],
    outcomes: Sequence[BusinessOutcome],
    *,
    step_outcomes: Sequence[StepRoutingOutcome] = (),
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
    turn_analytics = _turn_analytics(attempts)
    step_analytics = _step_analytics(
        attempts,
        step_outcomes,
        latest,
        accepted_tasks,
    )
    task_families = _task_family_analytics(
        attempts,
        step_outcomes,
        latest,
        accepted_tasks,
    )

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
        turn_model_switch_rate=turn_analytics["turn_model_switch_rate"],
        switch_reason_distribution=(
            turn_analytics["switch_reason_distribution"]),
        cache_epoch_changes_per_turn=(
            turn_analytics["cache_epoch_changes_per_turn"]),
        task_rework_rate=_rate(len(rework_tasks), len(latest)),
        step_score_coverage=step_analytics["step_score_coverage"],
        economy_step_acceptance_rate=(
            step_analytics["economy_step_acceptance_rate"]),
        return_to_premium_rate=(
            step_analytics["return_to_premium_rate"]),
        switch_induced_rework_rate=(
            step_analytics["switch_induced_rework_rate"]),
        cost_per_accepted_step_usd=(
            step_analytics["cost_per_accepted_step_usd"]),
        cheap_model_false_acceptance_rate=(
            step_analytics["cheap_model_false_acceptance_rate"]),
        escalation_recall_rate=(
            step_analytics["escalation_recall_rate"]),
        net_cost_after_cache_and_rework_usd=(
            round(total_cost, 9)
            if all(_attempt_cost_known(item) for item in attempts)
            else None
        ),
        gateway_cost_usd=round(total_cost, 9),
        accepted_task_cost_usd=round(accepted_cost, 9),
        cost_per_accepted_task_usd=_per_task_cost(
            accepted_cost, len(accepted_tasks)),
        routes=routes,
        task_families=task_families,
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
            "turn_metric_scope": (
                "trusted tenant/session/turn attempts; attempt retries are "
                "ordered by route decision"),
            "cache_epoch_change_formula": (
                "distinct cache_epoch transitions per routed turn"),
            "step_score_coverage_formula": (
                "scored unique steps / routed unique steps"),
            "return_to_premium_formula": (
                "economy steps explicitly marked return_to_premium / "
                "scored economy steps"),
            "switch_induced_rework_formula": (
                "return_to_premium steps marked rework / return_to_premium "
                "steps"),
            "cheap_model_false_acceptance_formula": (
                "accepted economy steps whose latest business task outcome "
                "is resolved and not accepted / accepted economy steps "
                "with a resolved outcome"),
            "escalation_recall_formula": (
                "rejected steps explicitly escalated / rejected steps"),
            "net_cost_formula": (
                "settled attempt cost; cache savings and retry/rework are "
                "already reflected and are not subtracted twice; null when "
                "any attempt cost is unknown"),
            **step_analytics["metadata"],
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


def _task_family_analytics(
    attempts: Sequence[GatewayAttemptMetrics],
    outcomes: Sequence[StepRoutingOutcome],
    latest: Mapping[str, BusinessOutcome],
    accepted_tasks: set[str],
) -> tuple[GatewayTaskFamilyRoutingAnalytics, ...]:
    attempt_groups: dict[str, list[GatewayAttemptMetrics]] = defaultdict(list)
    for attempt in attempts:
        attempt_groups[attempt.task_family or "unknown"].append(attempt)
    outcome_groups: dict[str, list[StepRoutingOutcome]] = defaultdict(list)
    for outcome in outcomes:
        outcome_groups[outcome.task_family or "unknown"].append(outcome)
    families = sorted(set(attempt_groups) | set(outcome_groups))
    output: list[GatewayTaskFamilyRoutingAnalytics] = []
    for family in families:
        family_attempts = attempt_groups.get(family, [])
        family_outcomes = outcome_groups.get(family, [])
        accepted = {
            _attempt_task_key(item)
            for item in family_attempts
            if _attempt_task_key(item) in accepted_tasks
        }
        accepted_cost = sum(
            item.actual_cost_usd for item in family_attempts
            if _attempt_task_key(item) in accepted_tasks
        )
        step = _step_analytics(
            family_attempts,
            family_outcomes,
            latest,
            accepted_tasks,
        )
        turn = _turn_analytics(family_attempts)
        output.append(GatewayTaskFamilyRoutingAnalytics(
            task_family=family,
            attempts=len(family_attempts),
            accepted_tasks=len(accepted),
            gateway_cost_usd=round(sum(
                item.actual_cost_usd for item in family_attempts), 9),
            cost_per_accepted_task_usd=_per_task_cost(
                accepted_cost, len(accepted)),
            cost_per_accepted_step_usd=(
                step["cost_per_accepted_step_usd"]),
            step_score_coverage=step["step_score_coverage"],
            economy_step_acceptance_rate=(
                step["economy_step_acceptance_rate"]),
            return_to_premium_rate=step["return_to_premium_rate"],
            switch_induced_rework_rate=(
                step["switch_induced_rework_rate"]),
            turn_model_switch_rate=(
                turn["turn_model_switch_rate"]),
        ))
    return tuple(output)


def _turn_analytics(
    attempts: Sequence[GatewayAttemptMetrics],
) -> _TurnAnalytics:
    groups: dict[str, list[GatewayAttemptMetrics]] = defaultdict(list)
    reason_counts: dict[str, int] = defaultdict(int)
    seen_decisions: set[str] = set()
    for attempt in attempts:
        turn_id = attempt.correlation.turn_id
        if turn_id:
            key = "\0".join((
                attempt.correlation.tenant_id or "local",
                attempt.correlation.session_id,
                turn_id,
            ))
            groups[key].append(attempt)
        decision_key = (
            attempt.route_decision_id
            or attempt.attempt_id
            or attempt.call_id
        )
        if (
            decision_key
            and decision_key not in seen_decisions
            and attempt.switch_reason
        ):
            seen_decisions.add(decision_key)
            reason_counts[attempt.switch_reason] += 1

    switched_turns = 0
    epoch_transitions = 0
    for items in groups.values():
        ordered = sorted(items, key=lambda item: (
            item.started_at,
            item.attempt_index,
            item.attempt_id,
        ))
        decisions: list[GatewayAttemptMetrics] = []
        seen: set[str] = set()
        for item in ordered:
            key = item.route_decision_id or item.attempt_id or item.call_id
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            decisions.append(item)
        if len({
            _model_route_key(item) for item in decisions
        }) > 1:
            switched_turns += 1
        epochs = [
            item.cache_epoch for item in decisions if item.cache_epoch
        ]
        epoch_transitions += sum(
            1 for left, right in zip(epochs, epochs[1:])
            if left != right
        )
    return {
        "turn_model_switch_rate": _rate(
            switched_turns, len(groups)),
        "cache_epoch_changes_per_turn": _rate(
            epoch_transitions, len(groups)),
        "switch_reason_distribution": dict(
            sorted(reason_counts.items())),
    }


def _step_analytics(
    attempts: Sequence[GatewayAttemptMetrics],
    outcomes: Sequence[StepRoutingOutcome],
    latest: Mapping[str, BusinessOutcome],
    accepted_tasks: set[str],
) -> _StepAnalytics:
    unique_outcomes = _latest_step_outcomes(outcomes)
    routed_keys = {
        _attempt_step_key(item)
        for item in attempts
        if _attempt_step_key(item)
    }
    if not routed_keys:
        routed_keys = {_step_outcome_key(item) for item in unique_outcomes}
    scored = [item for item in unique_outcomes if item.scored]
    accepted = [item for item in scored if item.accepted is True]
    economy_scored = [
        item for item in scored
        if ModelRouteTier(item.tier) is ModelRouteTier.ECONOMY
    ]
    economy_accepted = [
        item for item in economy_scored if item.accepted is True
    ]
    returned = [
        item for item in unique_outcomes
        if (
            item.return_to_premium
            and ModelRouteTier(item.tier) is ModelRouteTier.ECONOMY
        )
    ]
    switch_rework = [
        item for item in returned if item.rework
    ]
    rejected = [item for item in scored if item.accepted is False]
    escalated_rejected = [
        item for item in rejected if item.return_to_premium
    ]
    resolved_outcomes = {
        task_key: outcome for task_key, outcome in latest.items()
        if outcome.status is not OutcomeStatus.PENDING
    }
    linked_economy_accepted = [
        item for item in economy_accepted
        if (
            _step_task_key(item) in resolved_outcomes
            and _routing_plan_matches(
                item, resolved_outcomes[_step_task_key(item)])
        )
    ]
    false_acceptance = [
        item for item in linked_economy_accepted
        if _step_task_key(item) not in accepted_tasks
    ]
    accepted_costs, unknown_cost_steps = _accepted_step_costs(
        accepted, attempts)
    return {
        "step_score_coverage": _rate(
            len({_step_outcome_key(item) for item in scored}),
            len(routed_keys),
        ),
        "economy_step_acceptance_rate": _rate(
            len(economy_accepted), len(economy_scored)),
        "return_to_premium_rate": _rate(
            len(returned), len(economy_scored)),
        "switch_induced_rework_rate": _rate(
            len(switch_rework), len(returned)),
        "cost_per_accepted_step_usd": (
            _per_task_cost(accepted_costs, len(accepted))
            if unknown_cost_steps == 0 else None
        ),
        "cheap_model_false_acceptance_rate": _rate(
            len(false_acceptance), len(linked_economy_accepted)),
        "escalation_recall_rate": _rate(
            len(escalated_rejected), len(rejected)),
        "metadata": {
            "step_outcomes_total": len(unique_outcomes),
            "step_outcomes_scored": len(scored),
            "routed_steps": len(routed_keys),
            "accepted_steps": len(accepted),
            "economy_scored_steps": len(economy_scored),
            "economy_accepted_steps": len(economy_accepted),
            "return_to_premium_steps": len(returned),
            "switch_rework_steps": len(switch_rework),
            "rejected_steps": len(rejected),
            "escalated_rejected_steps": len(escalated_rejected),
            "cheap_false_acceptance_steps": len(false_acceptance),
            "accepted_step_unknown_cost_count": unknown_cost_steps,
        },
    }


def _latest_step_outcomes(
    outcomes: Sequence[StepRoutingOutcome],
) -> tuple[StepRoutingOutcome, ...]:
    selected: dict[tuple[str, str, str], StepRoutingOutcome] = {}
    for item in outcomes:
        key = _step_outcome_key(item)
        existing = selected.get(key)
        if existing is None or item.recorded_at >= existing.recorded_at:
            selected[key] = item
    return tuple(selected.values())


def _accepted_step_costs(
    accepted: Sequence[StepRoutingOutcome],
    attempts: Sequence[GatewayAttemptMetrics],
) -> tuple[float, int]:
    by_step: dict[tuple[str, str, str], list[GatewayAttemptMetrics]] = (
        defaultdict(list))
    for attempt in attempts:
        key = _attempt_step_key(attempt)
        if key:
            by_step[key].append(attempt)
    total = 0.0
    unknown = 0
    for item in accepted:
        key = _step_outcome_key(item)
        items = by_step.get(key)
        if items:
            known = all(_attempt_cost_known(attempt) for attempt in items)
            total += (
                sum(attempt.actual_cost_usd for attempt in items)
                if known else 0.0
            )
            unknown += 0 if known else 1
        else:
            total += item.cost_usd if item.cost_known else 0.0
            unknown += 0 if item.cost_known else 1
    return total, unknown


def _attempt_cost_known(attempt: GatewayAttemptMetrics) -> bool:
    source = str(attempt.usage_source or "").strip().lower()
    settlement = str(attempt.settlement_status or "").strip().lower()
    return bool(
        source
        and source not in {"unknown", "unavailable", "missing"}
        and settlement
        and settlement not in {"unknown", "unknown_hold"}
        and not attempt.unknown_hold
    )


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
        outcome.accepted_for_use
        and outcome.status is OutcomeStatus.SUCCESS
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


def _attempt_step_key(
    attempt: GatewayAttemptMetrics,
) -> tuple[str, str, str] | None:
    if not attempt.step_id:
        return None
    return (
        attempt.correlation.tenant_id or "local",
        attempt.correlation.task_id,
        attempt.step_id,
    )


def _step_outcome_key(
    outcome: StepRoutingOutcome,
) -> tuple[str, str, str]:
    return (
        outcome.tenant_id or "local",
        outcome.task_id,
        outcome.step_id,
    )


def _step_task_key(outcome: StepRoutingOutcome) -> str:
    return f"{outcome.tenant_id or 'local'}\0{outcome.task_id}"


def _routing_plan_matches(
    step: StepRoutingOutcome,
    outcome: BusinessOutcome,
) -> bool:
    return not (
        (
            step.routing_plan_id
            and outcome.routing_plan_id
            and step.routing_plan_id != outcome.routing_plan_id
        )
        or (
            step.task_family
            and outcome.task_family
            and step.task_family != outcome.task_family
        )
    )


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
