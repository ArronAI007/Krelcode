"""Deterministic model-tier routing and asymmetric autonomy gates."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence

from krelcode.contracts.gateway_routing_policy import (
    ModelRouteTier,
    ModelRouteSwitchAssessment,
    ModelRoutingAutonomyPolicy,
    ModelRoutingPlan,
    RouteAutonomyReport,
    StepRoutingDecision,
    StepRoutingOutcome,
    StepRoutingSignals,
    StepScoreStatus,
)


def decide_step_route(
    plan: ModelRoutingPlan,
    signals: StepRoutingSignals,
    *,
    economy_enabled: bool | None = None,
) -> StepRoutingDecision:
    """Select a tier from explicit signals, then let the Gateway rank targets."""

    autonomy_allowed = (
        not plan.economy_requires_autonomy
        if economy_enabled is None else bool(economy_enabled)
    )
    reasons: list[str] = []
    tier = ModelRouteTier.STANDARD
    previous = StepScoreStatus(signals.previous_step_status)

    premium_conditions = (
        signals.requires_design_judgement,
        signals.requires_unknown_root_cause,
        signals.is_error_recovery,
        signals.high_risk,
        (
            previous is StepScoreStatus.REJECTED
            and signals.unresolved_dependency
        ),
    )
    if any(premium_conditions):
        tier = ModelRouteTier.PREMIUM
        reasons.extend(
            name for name, matched in (
                ("requires_design_judgement",
                 signals.requires_design_judgement),
                ("requires_unknown_root_cause",
                 signals.requires_unknown_root_cause),
                ("is_error_recovery", signals.is_error_recovery),
                ("high_risk", signals.high_risk),
                ("failed_step_with_unresolved_dependency",
                 previous is StepScoreStatus.REJECTED
                 and signals.unresolved_dependency),
            )
            if matched
        )
    elif (
        previous is StepScoreStatus.REJECTED
        or signals.unresolved_dependency
    ):
        tier = ModelRouteTier.STANDARD
        reasons.append(
            "failed_or_unresolved_step_requires_standard_or_better")
    elif (
        signals.likely_simple
        and previous is StepScoreStatus.ACCEPTED
        and not signals.high_risk
    ):
        if autonomy_allowed and plan.profile(ModelRouteTier.ECONOMY):
            tier = ModelRouteTier.ECONOMY
            reasons.append(
                "simple_step_with_accepted_predecessor")
        else:
            reasons.append(
                "economy_not_enabled_by_autonomy_or_plan")
    else:
        reasons.append("insufficient_signals_for_economy_route")

    tier = _available_tier(plan, tier)
    profile = plan.profile(tier)
    if profile is None:
        raise ValueError(
            f"ModelRoutingPlan 缺少可用 tier: {tier.value}")
    decision_payload = {
        "plan_id": plan.plan_id,
        "plan_version": plan.version,
        "signals": signals.to_dict(),
        "tier": tier.value,
        "model_alias": profile.model_alias,
        "reasons": reasons,
    }
    decision_id = "route-" + hashlib.sha256(
        json.dumps(
            decision_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:24]
    return StepRoutingDecision(
        plan_id=plan.plan_id,
        plan_version=plan.version,
        step_id=signals.step_id,
        tier=tier,
        model_alias=profile.model_alias,
        reason="+".join(reasons),
        decision_id=decision_id,
        signals=signals,
        metadata={
            "economy_enabled": autonomy_allowed,
            "selection_order": "explicit_signals_then_plan_tier",
        },
    )


def evaluate_route_autonomy(
    outcomes: Sequence[StepRoutingOutcome],
    policy: ModelRoutingAutonomyPolicy | None = None,
    *,
    routed_steps: int | None = None,
    session_ids: Iterable[str] = (),
    task_family: str = "",
) -> RouteAutonomyReport:
    """Evaluate promotion and revocation with separate, asymmetric gates."""

    selected_policy = policy or ModelRoutingAutonomyPolicy()
    unique = tuple(
        item for item in _unique_outcomes(outcomes)
        if (
            item.tier is ModelRouteTier.ECONOMY
            and str(item.metadata.get("routing_mode") or "enabled")
            != "shadow"
            and (
                not task_family
                or item.task_family == str(task_family).strip()
            )
        )
    )
    scored = [item for item in unique if item.scored]
    accepted = [item for item in scored if item.accepted is True]
    scored_steps = len(scored)
    selected_routed_steps = max(
        scored_steps,
        int(routed_steps) if routed_steps is not None else scored_steps,
    )
    score_coverage = (
        scored_steps / selected_routed_steps
        if selected_routed_steps else None
    )
    acceptable_rate = (
        len(accepted) / scored_steps if scored_steps else None
    )
    sessions = {
        item.session_id for item in unique if item.session_id
    }
    sessions.update(
        str(item).strip() for item in session_ids if str(item).strip())

    reasons: list[str] = []
    promote = bool(
        scored_steps >= selected_policy.minimum_scored_steps
        and len(sessions) >= selected_policy.minimum_sessions
        and score_coverage is not None
        and score_coverage >= selected_policy.minimum_score_coverage
        and acceptable_rate is not None
        and acceptable_rate >= selected_policy.promote_acceptable_rate
    )
    if not promote:
        if scored_steps < selected_policy.minimum_scored_steps:
            reasons.append("insufficient_scored_steps_for_promotion")
        if len(sessions) < selected_policy.minimum_sessions:
            reasons.append("insufficient_sessions_for_promotion")
        if (
            score_coverage is None
            or score_coverage < selected_policy.minimum_score_coverage
        ):
            reasons.append("insufficient_score_coverage_for_promotion")
        if (
            acceptable_rate is None
            or acceptable_rate < selected_policy.promote_acceptable_rate
        ):
            reasons.append("acceptable_rate_below_promotion_gate")

    revoke = bool(
        scored_steps >= selected_policy.revoke_minimum_scored_steps
        and acceptable_rate is not None
        and acceptable_rate < selected_policy.revoke_acceptable_rate
    )
    if revoke:
        reasons.append("acceptable_rate_below_revocation_gate")

    return RouteAutonomyReport(
        promote=promote,
        revoke=revoke,
        scored_steps=scored_steps,
        routed_steps=selected_routed_steps,
        distinct_sessions=len(sessions),
        score_coverage=score_coverage,
        acceptable_rate=acceptable_rate,
        task_family=str(task_family).strip(),
        reasons=tuple(reasons),
        policy=selected_policy.to_dict(),
    )


def assess_route_switch_cost(
    plan: ModelRoutingPlan,
    current_tier: ModelRouteTier | str,
    candidate_tier: ModelRouteTier | str,
    *,
    reference_cost_usd: float | None,
    cache_rebuild_cost_usd: float = 0.0,
    expected_rework_cost_usd: float = 0.0,
    quality_escalation: bool = False,
) -> ModelRouteSwitchAssessment:
    """Compare estimated savings with cache and expected rework penalties."""

    current = ModelRouteTier(current_tier)
    candidate = ModelRouteTier(candidate_tier)
    current_profile = plan.profile(current)
    candidate_profile = plan.profile(candidate)
    if quality_escalation:
        return ModelRouteSwitchAssessment(
            current_tier=current,
            candidate_tier=candidate,
            current_estimated_cost_usd=None,
            candidate_estimated_cost_usd=None,
            cache_rebuild_cost_usd=cache_rebuild_cost_usd,
            expected_rework_cost_usd=expected_rework_cost_usd,
            switch_allowed=True,
            reason="quality_escalation_overrides_cost_gate",
        )
    if (
        reference_cost_usd is None
        or float(reference_cost_usd) <= 0.0
        or current_profile is None
        or candidate_profile is None
        or current_profile.cost_weight <= 0.0
    ):
        return ModelRouteSwitchAssessment(
            current_tier=current,
            candidate_tier=candidate,
            current_estimated_cost_usd=None,
            candidate_estimated_cost_usd=None,
            cache_rebuild_cost_usd=cache_rebuild_cost_usd,
            expected_rework_cost_usd=expected_rework_cost_usd,
            switch_allowed=None,
            reason="cost_evidence_unavailable",
        )
    reference = max(0.0, float(reference_cost_usd))
    current_cost = (
        reference * current_profile.cost_weight)
    candidate_cost = (
        reference * candidate_profile.cost_weight)
    penalty = (
        max(0.0, cache_rebuild_cost_usd)
        + max(0.0, expected_rework_cost_usd)
    )
    net_saving = current_cost - candidate_cost - penalty
    return ModelRouteSwitchAssessment(
        current_tier=current,
        candidate_tier=candidate,
        current_estimated_cost_usd=round(current_cost, 9),
        candidate_estimated_cost_usd=round(candidate_cost, 9),
        cache_rebuild_cost_usd=max(0.0, cache_rebuild_cost_usd),
        expected_rework_cost_usd=max(0.0, expected_rework_cost_usd),
        switch_allowed=net_saving >= 0.0,
        reason=(
            "estimated_saving_covers_switch_cost"
            if net_saving >= 0.0 else
            "estimated_saving_below_switch_cost"
        ),
        metadata={
            "net_estimated_saving_usd": round(net_saving, 9),
            "reference_cost_usd": round(reference, 9),
        },
    )


def evaluate_route_autonomy_by_family(
    outcomes: Sequence[StepRoutingOutcome],
    policy: ModelRoutingAutonomyPolicy | None = None,
    *,
    routed_steps_by_family: Mapping[str, int] | None = None,
) -> dict[str, RouteAutonomyReport]:
    """Evaluate trust independently for every observed task family."""

    families = sorted({
        item.task_family for item in outcomes if item.task_family
    })
    selected_policy = policy or ModelRoutingAutonomyPolicy()
    routed = routed_steps_by_family or {}
    return {
        family: evaluate_route_autonomy(
            outcomes,
            selected_policy,
            routed_steps=routed.get(family),
            task_family=family,
        )
        for family in families
    }


def _available_tier(
    plan: ModelRoutingPlan,
    requested: ModelRouteTier,
) -> ModelRouteTier:
    if plan.profile(requested) is not None:
        return requested
    order = {
        ModelRouteTier.ECONOMY: (
            ModelRouteTier.STANDARD,
            ModelRouteTier.PREMIUM,
        ),
        ModelRouteTier.STANDARD: (
            ModelRouteTier.PREMIUM,
            ModelRouteTier.ECONOMY,
        ),
        ModelRouteTier.PREMIUM: (
            ModelRouteTier.STANDARD,
            ModelRouteTier.ECONOMY,
        ),
    }
    for candidate in order[requested]:
        if plan.profile(candidate) is not None:
            return candidate
    return ModelRouteTier(plan.default_tier)


def _unique_outcomes(
    outcomes: Sequence[StepRoutingOutcome],
) -> tuple[StepRoutingOutcome, ...]:
    selected: dict[tuple[str, str, str], StepRoutingOutcome] = {}
    for item in outcomes:
        key = (item.tenant_id, item.task_id, item.step_id)
        existing = selected.get(key)
        if existing is None or item.recorded_at >= existing.recorded_at:
            selected[key] = item
    return tuple(selected.values())


__all__ = [
    "assess_route_switch_cost",
    "decide_step_route",
    "evaluate_route_autonomy",
    "evaluate_route_autonomy_by_family",
]
