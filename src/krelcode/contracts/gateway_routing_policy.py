"""Deterministic model-routing plans, turn pins and step outcomes."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


def _text(value: object) -> str:
    return str(value or "").strip()


def _clamp(value: object) -> float:
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        number = 0.0
    return min(1.0, max(0.0, number))


class ModelRouteTier(str, Enum):
    ECONOMY = "economy"
    STANDARD = "standard"
    PREMIUM = "premium"


class ModelRoutingMode(str, Enum):
    OFF = "off"
    SHADOW = "shadow"
    ENABLED = "enabled"


class ModelRouteSwitchReason(str, Enum):
    INITIAL_SELECTION = "initial_selection"
    NEW_TURN = "new_turn"
    CONTEXT_COMPACTION = "context_compaction"
    CONTEXT_REBUILD = "context_rebuild"
    QUALITY_ESCALATION = "quality_escalation"
    AVAILABILITY_FALLBACK = "availability_fallback"
    MANUAL_SWITCH = "manual_switch"
    CACHE_EPOCH_REFRESH = "cache_epoch_refresh"


class StepScoreStatus(str, Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNSCORED = "unscored"


class StepEvidenceSource(str, Enum):
    TEST = "test"
    VERIFIER = "verifier"
    USER_FEEDBACK = "user_feedback"
    CI = "ci"
    INCIDENT = "incident"
    TOOL_RESULT = "tool_result"
    RECOVERY = "recovery"
    MANUAL = "manual"
    NONE = "none"


@dataclass(frozen=True)
class ModelRoutingProfile:
    tier: ModelRouteTier | str
    model_alias: str
    cost_weight: float = 1.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tier", ModelRouteTier(self.tier))
        object.__setattr__(
            self, "model_alias", _text(self.model_alias))
        if not self.model_alias:
            raise ValueError("ModelRoutingProfile.model_alias 不能为空")
        object.__setattr__(
            self, "cost_weight", max(0.0, float(self.cost_weight)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "tier": ModelRouteTier(self.tier).value,
            "model_alias": self.model_alias,
            "cost_weight": self.cost_weight,
            "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class ModelRoutingAutonomyPolicy:
    """Asymmetric promotion and revocation gates for economy routing."""

    minimum_scored_steps: int = 30
    minimum_sessions: int = 3
    minimum_score_coverage: float = 0.60
    promote_acceptable_rate: float = 0.85
    revoke_minimum_scored_steps: int = 30
    revoke_acceptable_rate: float = 0.70

    def __post_init__(self) -> None:
        for name in (
            "minimum_scored_steps",
            "minimum_sessions",
            "revoke_minimum_scored_steps",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in (
            "minimum_score_coverage",
            "promote_acceptable_rate",
            "revoke_acceptable_rate",
        ):
            object.__setattr__(
                self, name, _clamp(getattr(self, name)))
        if (
            self.minimum_scored_steps
            < self.revoke_minimum_scored_steps
        ):
            raise ValueError(
                "放权最小样本数不能小于收回最小样本数")
        if self.promote_acceptable_rate < self.revoke_acceptable_rate:
            raise ValueError(
                "放权接受率门槛不能低于收回接受率门槛")

    def to_dict(self) -> dict[str, object]:
        return {
            "minimum_scored_steps": self.minimum_scored_steps,
            "minimum_sessions": self.minimum_sessions,
            "minimum_score_coverage": self.minimum_score_coverage,
            "promote_acceptable_rate": self.promote_acceptable_rate,
            "revoke_minimum_scored_steps": (
                self.revoke_minimum_scored_steps),
            "revoke_acceptable_rate": self.revoke_acceptable_rate,
        }


@dataclass(frozen=True)
class ModelRoutingPlan:
    """Stable candidate tiers pinned to a task or release identity."""

    plan_id: str
    version: str
    purpose: str
    profiles: tuple[ModelRoutingProfile, ...]
    quality_floor: float = 0.0
    default_tier: ModelRouteTier | str = ModelRouteTier.STANDARD
    acceptance_contract: tuple[str, ...] = ()
    economy_requires_autonomy: bool = True
    autonomy_policy: ModelRoutingAutonomyPolicy = field(
        default_factory=ModelRoutingAutonomyPolicy)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("plan_id", "version", "purpose"):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.plan_id or not self.version or not self.purpose:
            raise ValueError(
                "ModelRoutingPlan.plan_id/version/purpose 不能为空")
        profiles = tuple(self.profiles)
        tiers = [ModelRouteTier(item.tier) for item in profiles]
        if len(set(tiers)) != len(tiers):
            raise ValueError("ModelRoutingPlan 每个 tier 只能出现一次")
        if ModelRouteTier.STANDARD not in tiers:
            raise ValueError("ModelRoutingPlan 必须包含 standard profile")
        object.__setattr__(self, "profiles", profiles)
        object.__setattr__(self, "quality_floor", _clamp(
            self.quality_floor))
        object.__setattr__(
            self, "default_tier", ModelRouteTier(self.default_tier))
        object.__setattr__(
            self,
            "acceptance_contract",
            tuple(dict.fromkeys(
                _text(item) for item in self.acceptance_contract
                if _text(item)
            )),
        )
        object.__setattr__(
            self,
            "economy_requires_autonomy",
            bool(self.economy_requires_autonomy),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def digest_fields(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "version": self.version,
            "purpose": self.purpose,
            "profiles": [
                item.to_dict() for item in self.profiles
            ],
            "quality_floor": self.quality_floor,
            "default_tier": ModelRouteTier(self.default_tier).value,
            "acceptance_contract": list(self.acceptance_contract),
            "economy_requires_autonomy": self.economy_requires_autonomy,
            "autonomy_policy": self.autonomy_policy.to_dict(),
        }

    def profile(self, tier: ModelRouteTier | str) -> ModelRoutingProfile | None:
        selected = ModelRouteTier(tier)
        return next(
            (
                item for item in self.profiles
                if ModelRouteTier(item.tier) is selected
            ),
            None,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            **self.digest_fields,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class StepRoutingSignals:
    """Content-free evidence used by the deterministic step router."""

    step_id: str = ""
    previous_step_status: StepScoreStatus | str = (
        StepScoreStatus.UNSCORED)
    likely_simple: bool = False
    unresolved_dependency: bool = False
    requires_design_judgement: bool = False
    requires_unknown_root_cause: bool = False
    is_error_recovery: bool = False
    high_risk: bool = False
    budget_pressure: bool = False
    cache_epoch: str = ""
    task_family: str = ""
    evidence_source: StepEvidenceSource | str = StepEvidenceSource.NONE
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("step_id", "cache_epoch", "task_family"):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(
            self,
            "previous_step_status",
            StepScoreStatus(self.previous_step_status),
        )
        object.__setattr__(
            self,
            "evidence_source",
            StepEvidenceSource(self.evidence_source),
        )
        for name in (
            "likely_simple",
            "unresolved_dependency",
            "requires_design_judgement",
            "requires_unknown_root_cause",
            "is_error_recovery",
            "high_risk",
            "budget_pressure",
        ):
            object.__setattr__(
                self, name, bool(getattr(self, name)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "StepRoutingSignals":
        metadata = raw.get("metadata")
        return cls(
            step_id=str(raw.get("step_id") or ""),
            previous_step_status=str(
                raw.get("previous_step_status") or "unscored"),
            likely_simple=bool(raw.get("likely_simple", False)),
            unresolved_dependency=bool(
                raw.get("unresolved_dependency", False)),
            requires_design_judgement=bool(
                raw.get("requires_design_judgement", False)),
            requires_unknown_root_cause=bool(
                raw.get("requires_unknown_root_cause", False)),
            is_error_recovery=bool(
                raw.get("is_error_recovery", False)),
            high_risk=bool(raw.get("high_risk", False)),
            budget_pressure=bool(raw.get("budget_pressure", False)),
            cache_epoch=str(raw.get("cache_epoch") or ""),
            task_family=str(raw.get("task_family") or ""),
            evidence_source=str(
                raw.get("evidence_source") or "none"),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "step_id": self.step_id,
            "previous_step_status": StepScoreStatus(
                self.previous_step_status).value,
            "likely_simple": self.likely_simple,
            "unresolved_dependency": self.unresolved_dependency,
            "requires_design_judgement": (
                self.requires_design_judgement),
            "requires_unknown_root_cause": (
                self.requires_unknown_root_cause),
            "is_error_recovery": self.is_error_recovery,
            "high_risk": self.high_risk,
            "budget_pressure": self.budget_pressure,
            "cache_epoch": self.cache_epoch,
            "task_family": self.task_family,
            "evidence_source": StepEvidenceSource(
                self.evidence_source).value,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class StepRoutingDecision:
    plan_id: str
    plan_version: str
    step_id: str
    tier: ModelRouteTier | str
    model_alias: str
    reason: str
    decision_id: str
    signals: StepRoutingSignals = field(
        default_factory=StepRoutingSignals)
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "plan_id",
            "plan_version",
            "step_id",
            "model_alias",
            "reason",
            "decision_id",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(self, "tier", ModelRouteTier(self.tier))
        if not self.model_alias:
            raise ValueError("StepRoutingDecision.model_alias 不能为空")
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "plan_version": self.plan_version,
            "step_id": self.step_id,
            "tier": ModelRouteTier(self.tier).value,
            "model_alias": self.model_alias,
            "reason": self.reason,
            "decision_id": self.decision_id,
            "signals": self.signals.to_dict(),
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TurnModelPin:
    turn_route_key: str
    plan_id: str
    plan_version: str
    step_id: str
    tier: ModelRouteTier | str
    model_alias: str
    route_decision_id: str
    route_epoch_id: str
    cache_epoch: str
    switch_reason: ModelRouteSwitchReason | str
    task_family: str = ""
    task_binding_key: str = ""
    pinned_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "tier", ModelRouteTier(self.tier))
        object.__setattr__(
            self,
            "switch_reason",
            ModelRouteSwitchReason(self.switch_reason),
        )
        for name in (
            "turn_route_key",
            "plan_id",
            "plan_version",
            "step_id",
            "model_alias",
            "route_decision_id",
            "route_epoch_id",
            "cache_epoch",
            "task_family",
            "task_binding_key",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(
            self, "pinned_at", max(0.0, float(self.pinned_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "turn_route_key": self.turn_route_key,
            "plan_id": self.plan_id,
            "plan_version": self.plan_version,
            "step_id": self.step_id,
            "tier": ModelRouteTier(self.tier).value,
            "model_alias": self.model_alias,
            "route_decision_id": self.route_decision_id,
            "route_epoch_id": self.route_epoch_id,
            "cache_epoch": self.cache_epoch,
            "task_family": self.task_family,
            "task_binding_key": self.task_binding_key,
            "switch_reason": ModelRouteSwitchReason(
                self.switch_reason).value,
            "pinned_at": self.pinned_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "TurnModelPin":
        metadata = raw.get("metadata")
        return cls(
            turn_route_key=str(raw.get("turn_route_key") or ""),
            plan_id=str(raw.get("plan_id") or ""),
            plan_version=str(raw.get("plan_version") or ""),
            step_id=str(raw.get("step_id") or ""),
            tier=str(raw.get("tier") or "standard"),
            model_alias=str(raw.get("model_alias") or ""),
            route_decision_id=str(
                raw.get("route_decision_id") or ""),
            route_epoch_id=str(raw.get("route_epoch_id") or ""),
            cache_epoch=str(raw.get("cache_epoch") or ""),
            task_family=str(raw.get("task_family") or ""),
            task_binding_key=str(
                raw.get("task_binding_key") or ""),
            switch_reason=str(
                raw.get("switch_reason") or "initial_selection"),
            pinned_at=float(str(raw.get("pinned_at") or 0.0)),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class StepRoutingOutcome:
    """Explicitly scored step evidence; silence is never acceptance."""

    task_id: str
    step_id: str
    status: StepScoreStatus | str
    route_decision_id: str = ""
    tenant_id: str = ""
    turn_id: str = ""
    session_id: str = ""
    model_route_id: str = ""
    routing_plan_id: str = ""
    routing_plan_version: str = ""
    task_family: str = ""
    tier: ModelRouteTier | str = ModelRouteTier.STANDARD
    evidence_source: StepEvidenceSource | str = StepEvidenceSource.NONE
    return_to_premium: bool = False
    rework: bool = False
    cost_usd: float = 0.0
    cost_known: bool = True
    net_token_savings_usd: float = 0.0
    recorded_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "task_id",
            "step_id",
            "route_decision_id",
            "tenant_id",
            "turn_id",
            "session_id",
            "model_route_id",
            "routing_plan_id",
            "routing_plan_version",
            "task_family",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.task_id or not self.step_id:
            raise ValueError(
                "StepRoutingOutcome 需要 task_id 和 step_id")
        object.__setattr__(
            self, "status", StepScoreStatus(self.status))
        object.__setattr__(self, "tier", ModelRouteTier(self.tier))
        object.__setattr__(
            self,
            "evidence_source",
            StepEvidenceSource(self.evidence_source),
        )
        if (
            StepScoreStatus(self.status) is not StepScoreStatus.UNSCORED
            and StepEvidenceSource(self.evidence_source)
            is StepEvidenceSource.NONE
        ):
            raise ValueError(
                "已评分 StepRoutingOutcome 必须提供显式 evidence_source")
        for name in (
            "return_to_premium",
            "rework",
        ):
            object.__setattr__(
                self, name, bool(getattr(self, name)))
        object.__setattr__(
            self, "cost_usd", max(0.0, float(self.cost_usd)))
        object.__setattr__(
            self, "cost_known", bool(self.cost_known))
        object.__setattr__(
            self,
            "net_token_savings_usd",
            float(self.net_token_savings_usd),
        )
        object.__setattr__(
            self, "recorded_at", max(0.0, float(self.recorded_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def scored(self) -> bool:
        return StepScoreStatus(self.status) is not StepScoreStatus.UNSCORED

    @property
    def accepted(self) -> bool | None:
        status = StepScoreStatus(self.status)
        if status is StepScoreStatus.UNSCORED:
            return None
        return status is StepScoreStatus.ACCEPTED

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "step_id": self.step_id,
            "status": StepScoreStatus(self.status).value,
            "route_decision_id": self.route_decision_id,
            "tenant_id": self.tenant_id,
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "model_route_id": self.model_route_id,
            "routing_plan_id": self.routing_plan_id,
            "routing_plan_version": self.routing_plan_version,
            "task_family": self.task_family,
            "tier": ModelRouteTier(self.tier).value,
            "evidence_source": StepEvidenceSource(
                self.evidence_source).value,
            "return_to_premium": self.return_to_premium,
            "rework": self.rework,
            "cost_usd": self.cost_usd,
            "cost_known": self.cost_known,
            "net_token_savings_usd": self.net_token_savings_usd,
            "recorded_at": self.recorded_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "StepRoutingOutcome":
        metadata = raw.get("metadata")
        return cls(
            task_id=str(raw.get("task_id") or ""),
            step_id=str(raw.get("step_id") or ""),
            status=str(raw.get("status") or "unscored"),
            route_decision_id=str(
                raw.get("route_decision_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            turn_id=str(raw.get("turn_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            model_route_id=str(raw.get("model_route_id") or ""),
            routing_plan_id=str(raw.get("routing_plan_id") or ""),
            routing_plan_version=str(
                raw.get("routing_plan_version") or ""),
            task_family=str(raw.get("task_family") or ""),
            tier=str(raw.get("tier") or "standard"),
            evidence_source=str(
                raw.get("evidence_source") or "none"),
            return_to_premium=bool(
                raw.get("return_to_premium", False)),
            rework=bool(raw.get("rework", False)),
            cost_usd=float(str(raw.get("cost_usd") or 0.0)),
            cost_known=bool(raw.get("cost_known", True)),
            net_token_savings_usd=float(str(
                raw.get("net_token_savings_usd") or 0.0)),
            recorded_at=float(str(raw.get("recorded_at") or 0.0)),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class RouteAutonomyReport:
    promote: bool
    revoke: bool
    scored_steps: int
    routed_steps: int
    distinct_sessions: int
    score_coverage: float | None
    acceptable_rate: float | None
    task_family: str = ""
    reasons: tuple[str, ...] = ()
    policy: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_family", _text(self.task_family))
        object.__setattr__(
            self, "reasons", tuple(dict.fromkeys(self.reasons)))
        object.__setattr__(
            self, "policy", MappingProxyType(dict(self.policy)))

    def to_dict(self) -> dict[str, object]:
        return {
            "promote": self.promote,
            "revoke": self.revoke,
            "scored_steps": self.scored_steps,
            "routed_steps": self.routed_steps,
            "distinct_sessions": self.distinct_sessions,
            "score_coverage": self.score_coverage,
            "acceptable_rate": self.acceptable_rate,
            "task_family": self.task_family,
            "reasons": list(self.reasons),
            "policy": dict(self.policy),
        }


@dataclass(frozen=True)
class ModelRouteSwitchAssessment:
    current_tier: ModelRouteTier | str
    candidate_tier: ModelRouteTier | str
    current_estimated_cost_usd: float | None
    candidate_estimated_cost_usd: float | None
    cache_rebuild_cost_usd: float
    expected_rework_cost_usd: float
    switch_allowed: bool | None
    reason: str
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "current_tier", ModelRouteTier(self.current_tier))
        object.__setattr__(
            self, "candidate_tier", ModelRouteTier(self.candidate_tier))
        object.__setattr__(
            self, "cache_rebuild_cost_usd",
            max(0.0, float(self.cache_rebuild_cost_usd)))
        object.__setattr__(
            self, "expected_rework_cost_usd",
            max(0.0, float(self.expected_rework_cost_usd)))
        object.__setattr__(
            self, "reason", _text(self.reason))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "current_tier": ModelRouteTier(self.current_tier).value,
            "candidate_tier": ModelRouteTier(self.candidate_tier).value,
            "current_estimated_cost_usd": (
                self.current_estimated_cost_usd),
            "candidate_estimated_cost_usd": (
                self.candidate_estimated_cost_usd),
            "cache_rebuild_cost_usd": self.cache_rebuild_cost_usd,
            "expected_rework_cost_usd": self.expected_rework_cost_usd,
            "switch_allowed": self.switch_allowed,
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RoutingTaskState:
    """Durable routing facts kept with authoritative task state."""

    turn_model_pin: TurnModelPin | None = None
    cache_epoch: str = "0"
    cache_epoch_reason: str = ""
    task_family: str = ""
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "cache_epoch", "cache_epoch_reason", "task_family",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "turn_model_pin": (
                self.turn_model_pin.to_dict()
                if self.turn_model_pin is not None else None),
            "cache_epoch": self.cache_epoch,
            "cache_epoch_reason": self.cache_epoch_reason,
            "task_family": self.task_family,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "RoutingTaskState":
        pin_raw = raw.get("turn_model_pin")
        return cls(
            turn_model_pin=(
                TurnModelPin.from_mapping(pin_raw)
                if isinstance(pin_raw, Mapping) else None
            ),
            cache_epoch=str(raw.get("cache_epoch") or "0"),
            cache_epoch_reason=str(
                raw.get("cache_epoch_reason") or ""),
            task_family=str(raw.get("task_family") or ""),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


__all__ = [
    "ModelRouteSwitchReason",
    "ModelRouteSwitchAssessment",
    "ModelRoutingMode",
    "ModelRouteTier",
    "ModelRoutingAutonomyPolicy",
    "ModelRoutingPlan",
    "ModelRoutingProfile",
    "RouteAutonomyReport",
    "RoutingTaskState",
    "StepEvidenceSource",
    "StepRoutingDecision",
    "StepRoutingOutcome",
    "StepRoutingSignals",
    "StepScoreStatus",
    "TurnModelPin",
]
