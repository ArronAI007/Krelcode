"""Deterministic model-tier selection policy.

The tier decision is a pure function of the explicit routing plan and the
per-step signals, so it lives in ``contracts``: the gateway applies it and the
benchmark replay adapter re-evaluates the same function without importing a
gateway adapter.  Ranking targets, provider health and cost accounting stay in
the gateway layer.
"""

from __future__ import annotations

import hashlib
import json
from typing import Iterable, Mapping, Sequence

from .gateway_routing_policy import (
    ModelRouteTier,
    ModelRoutingPlan,
    StepRoutingDecision,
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
    elif signals.budget_pressure and plan.profile(ModelRouteTier.ECONOMY):
        tier = ModelRouteTier.ECONOMY
        reasons.append("token_budget_usage_over_70_percent")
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


__all__ = ["decide_step_route"]
