"""Side-effect-free replay of deterministic model-routing decisions."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Sequence

from krelcode.contracts.change_admission import EvaluationCheck
from krelcode.contracts.gateway_routing_policy import (
    ModelRouteTier,
    ModelRoutingPlan,
    StepRoutingSignals,
)
from krelcode.contracts.model_routing import decide_step_route


@dataclass(frozen=True)
class RoutingReplayCase:
    step_id: str
    signals: StepRoutingSignals
    observed_tier: ModelRouteTier | str
    observed_cost_usd: float = 0.0
    observed_accepted: bool | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "step_id", str(self.step_id or "").strip())
        if not self.step_id:
            raise ValueError("RoutingReplayCase.step_id 不能为空")
        object.__setattr__(
            self, "observed_tier", ModelRouteTier(self.observed_tier))
        object.__setattr__(
            self, "observed_cost_usd",
            max(0.0, float(self.observed_cost_usd)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class RoutingReplayStep:
    step_id: str
    observed_tier: str
    replayed_tier: str
    changed: bool
    direction: str
    observed_cost_usd: float
    estimated_replay_cost_usd: float | None
    observed_accepted: bool | None
    quality_risk: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "step_id": self.step_id,
            "observed_tier": self.observed_tier,
            "replayed_tier": self.replayed_tier,
            "changed": self.changed,
            "direction": self.direction,
            "observed_cost_usd": self.observed_cost_usd,
            "estimated_replay_cost_usd": (
                self.estimated_replay_cost_usd),
            "observed_accepted": self.observed_accepted,
            "quality_risk": self.quality_risk,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ModelRoutingReplayReport:
    plan_id: str
    plan_version: str
    steps: tuple[RoutingReplayStep, ...]
    changed_steps: int
    downgrade_steps: int
    upgrade_steps: int
    quality_risk_steps: int
    observed_cost_usd: float
    estimated_replay_cost_usd: float | None
    passed: bool
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "steps", tuple(self.steps))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "plan_version": self.plan_version,
            "steps": [item.to_dict() for item in self.steps],
            "changed_steps": self.changed_steps,
            "downgrade_steps": self.downgrade_steps,
            "upgrade_steps": self.upgrade_steps,
            "quality_risk_steps": self.quality_risk_steps,
            "observed_cost_usd": self.observed_cost_usd,
            "estimated_replay_cost_usd": (
                self.estimated_replay_cost_usd),
            "estimated_cost_delta_usd": (
                self.estimated_replay_cost_usd - self.observed_cost_usd
                if self.estimated_replay_cost_usd is not None else None
            ),
            "passed": self.passed,
            "metadata": dict(self.metadata),
        }

    def evaluation_check(self) -> EvaluationCheck:
        return EvaluationCheck(
            name="routing_replay",
            passed=self.passed,
            reason=(
                "routing replay passed"
                if self.passed else
                f"routing replay found {self.quality_risk_steps} "
                "quality-risk downgrade(s)"
            ),
            score=(
                1.0
                if self.passed else
                max(0.0, 1.0 - self.quality_risk_steps
                    / max(1, len(self.steps)))
            ),
            evidence=(),
            threshold=0.0,
        )


def replay_model_routing(
    plan: ModelRoutingPlan,
    cases: Sequence[RoutingReplayCase],
    *,
    economy_enabled: bool | None = None,
) -> ModelRoutingReplayReport:
    results: list[RoutingReplayStep] = []
    observed_cost = 0.0
    estimated_cost = 0.0
    can_estimate_cost = True
    rank = {
        ModelRouteTier.ECONOMY: 0,
        ModelRouteTier.STANDARD: 1,
        ModelRouteTier.PREMIUM: 2,
    }
    for case in cases:
        decision = decide_step_route(
            plan,
            case.signals,
            economy_enabled=economy_enabled,
        )
        observed_tier = ModelRouteTier(case.observed_tier)
        replayed_tier = ModelRouteTier(decision.tier)
        direction = (
            "unchanged"
            if observed_tier is replayed_tier else
            "downgrade"
            if rank[replayed_tier] < rank[observed_tier] else
            "upgrade"
        )
        observed_profile = plan.profile(observed_tier)
        replayed_profile = plan.profile(replayed_tier)
        if (
            observed_profile is None
            or replayed_profile is None
            or observed_profile.cost_weight <= 0
        ):
            estimated_step_cost = None
            can_estimate_cost = False
        else:
            estimated_step_cost = (
                case.observed_cost_usd
                * replayed_profile.cost_weight
                / observed_profile.cost_weight
            )
            estimated_cost += estimated_step_cost
        observed_cost += case.observed_cost_usd
        quality_risk = bool(
            direction == "downgrade"
            and case.observed_accepted is False
        )
        results.append(RoutingReplayStep(
            step_id=case.step_id,
            observed_tier=observed_tier.value,
            replayed_tier=replayed_tier.value,
            changed=observed_tier is not replayed_tier,
            direction=direction,
            observed_cost_usd=round(case.observed_cost_usd, 9),
            estimated_replay_cost_usd=(
                round(estimated_step_cost, 9)
                if estimated_step_cost is not None else None
            ),
            observed_accepted=case.observed_accepted,
            quality_risk=quality_risk,
            reason=decision.reason,
        ))
    changed = sum(1 for item in results if item.changed)
    downgrades = sum(1 for item in results if item.direction == "downgrade")
    upgrades = sum(1 for item in results if item.direction == "upgrade")
    risks = sum(1 for item in results if item.quality_risk)
    return ModelRoutingReplayReport(
        plan_id=plan.plan_id,
        plan_version=plan.version,
        steps=tuple(results),
        changed_steps=changed,
        downgrade_steps=downgrades,
        upgrade_steps=upgrades,
        quality_risk_steps=risks,
        observed_cost_usd=round(observed_cost, 9),
        estimated_replay_cost_usd=(
            round(estimated_cost, 9) if can_estimate_cost else None
        ),
        passed=risks == 0,
        metadata={
            "execution": "routing_decisions_only",
            "model_calls": 0,
            "tool_calls": 0,
            "production_side_effects": 0,
            "cost_estimation": (
                "profile_cost_weight_scaled_from_observed_cost"
                if can_estimate_cost else
                "unknown_missing_profile_or_nonpositive_weight"
            ),
        },
    )


__all__ = [
    "ModelRoutingReplayReport",
    "RoutingReplayCase",
    "RoutingReplayStep",
    "replay_model_routing",
]
