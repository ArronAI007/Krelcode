"""Provider-neutral model and endpoint routing decisions.

Model routing chooses a logical model candidate after capability and quality
gates. Endpoint routing is deliberately separate: it selects a concrete
serving instance for the already-selected model. Krelcode currently exposes
one implicit endpoint per configured provider; no endpoint pool is implied.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


def _text(value: object) -> str:
    return str(value or "").strip()


def _score(value: object) -> float:
    try:
        number = float(str(value))
    except (TypeError, ValueError):
        number = 0.0
    return min(1.0, max(0.0, number))


@dataclass(frozen=True)
class ModelRouteTarget:
    provider: str
    model: str = ""
    model_version: str = ""
    quality_score: float = 0.0
    weight: int = 1
    enabled: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("provider", "model", "model_version"):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.provider:
            raise ValueError("ModelRouteTarget.provider 不能为空")
        object.__setattr__(self, "quality_score", _score(self.quality_score))
        object.__setattr__(self, "weight", max(1, int(self.weight)))
        object.__setattr__(self, "enabled", bool(self.enabled))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ModelAlias:
    """Stable logical model name mapped to concrete provider/model targets."""

    alias: str
    version: str
    targets: tuple[ModelRouteTarget, ...]
    minimum_quality_score: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "alias", _text(self.alias))
        object.__setattr__(self, "version", _text(self.version))
        if not self.alias or not self.version:
            raise ValueError("ModelAlias.alias/version 不能为空")
        targets = tuple(self.targets)
        if not targets:
            raise ValueError("ModelAlias 至少需要一个目标")
        providers = [target.provider for target in targets]
        if len(set(providers)) != len(providers):
            raise ValueError("ModelAlias 同一 provider 只能出现一次")
        object.__setattr__(self, "targets", targets)
        object.__setattr__(
            self,
            "minimum_quality_score",
            _score(self.minimum_quality_score),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ModelRouteCandidate:
    provider: str
    model: str
    model_version: str
    quality_score: float
    weight: int
    cost_class: str

    def __post_init__(self) -> None:
        for name in (
            "provider", "model", "model_version", "cost_class",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(self, "quality_score", _score(self.quality_score))
        object.__setattr__(self, "weight", max(1, int(self.weight)))

    @property
    def route_id(self) -> str:
        version = self.model_version or self.model
        return f"{self.provider}/{version}"


@dataclass(frozen=True)
class ModelRouteRejection:
    provider: str
    model: str = ""
    reason: str = ""

    def __post_init__(self) -> None:
        for name in ("provider", "model", "reason"):
            object.__setattr__(
                self, name, _text(getattr(self, name)))


@dataclass(frozen=True)
class AdaptiveEndpointSelectionPolicy:
    """Runtime endpoint ordering inside the already published candidate set."""

    enabled: bool = False
    allowed_providers: tuple[str, ...] = ()
    may_expand_models: bool = False
    may_change_data_region: bool = False
    may_change_tool_scope: bool = False
    may_change_budget_scope: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "enabled", bool(self.enabled))
        object.__setattr__(
            self,
            "allowed_providers",
            tuple(dict.fromkeys(
                _text(item) for item in self.allowed_providers
                if _text(item)
            )),
        )
        forbidden = {
            "may_expand_models": self.may_expand_models,
            "may_change_data_region": self.may_change_data_region,
            "may_change_tool_scope": self.may_change_tool_scope,
            "may_change_budget_scope": self.may_change_budget_scope,
        }
        enabled = [name for name, value in forbidden.items() if value]
        if enabled:
            raise ValueError(
                "Adaptive endpoint policy 不能扩大治理范围: "
                + ", ".join(enabled))

    def to_dict(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "allowed_providers": list(self.allowed_providers),
            "may_expand_models": self.may_expand_models,
            "may_change_data_region": self.may_change_data_region,
            "may_change_tool_scope": self.may_change_tool_scope,
            "may_change_budget_scope": self.may_change_budget_scope,
        }


@dataclass(frozen=True)
class ModelRouteDecision:
    requested_model: str
    logical_model: str
    logical_version: str
    selected_provider: str = ""
    selected_model: str = ""
    selected_model_version: str = ""
    candidates: tuple[ModelRouteCandidate, ...] = ()
    rejected_candidates: tuple[ModelRouteRejection, ...] = ()
    quality_floor: float = 0.0
    selection_reason: str = ""
    signal_at: float = 0.0
    alias_applied: bool = False
    fallback_chain: tuple[str, ...] = ()
    routing_plan_id: str = ""
    routing_plan_version: str = ""
    route_tier: str = ""
    route_decision_id: str = ""
    route_epoch_id: str = ""
    turn_route_key: str = ""
    cache_epoch: str = ""
    task_family: str = ""
    routing_mode: str = ""
    switch_reason: str = ""
    step_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "requested_model",
            "logical_model",
            "logical_version",
            "selected_provider",
            "selected_model",
            "selected_model_version",
            "selection_reason",
            "routing_plan_id",
            "routing_plan_version",
            "route_tier",
            "route_decision_id",
            "route_epoch_id",
            "turn_route_key",
            "cache_epoch",
            "task_family",
            "routing_mode",
            "switch_reason",
            "step_id",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(self, "quality_floor", _score(self.quality_floor))
        object.__setattr__(self, "signal_at", max(
            0.0, float(self.signal_at)))
        object.__setattr__(self, "alias_applied", bool(self.alias_applied))
        object.__setattr__(
            self, "candidates", tuple(self.candidates))
        object.__setattr__(
            self, "rejected_candidates",
            tuple(self.rejected_candidates),
        )
        object.__setattr__(
            self,
            "fallback_chain",
            tuple(dict.fromkeys(
                _text(item) for item in self.fallback_chain if _text(item)
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "requested_model": self.requested_model,
            "logical_model": self.logical_model,
            "logical_version": self.logical_version,
            "selected_provider": self.selected_provider,
            "selected_model": self.selected_model,
            "selected_model_version": self.selected_model_version,
            "candidates": [
                {
                    "provider": item.provider,
                    "model": item.model,
                    "model_version": item.model_version,
                    "quality_score": item.quality_score,
                    "weight": item.weight,
                    "cost_class": item.cost_class,
                    "route_id": item.route_id,
                }
                for item in self.candidates
            ],
            "rejected_candidates": [
                {
                    "provider": item.provider,
                    "model": item.model,
                    "reason": item.reason,
                }
                for item in self.rejected_candidates
            ],
            "quality_floor": self.quality_floor,
            "selection_reason": self.selection_reason,
            "signal_at": self.signal_at,
            "alias_applied": self.alias_applied,
            "fallback_chain": list(self.fallback_chain),
            "routing_plan_id": self.routing_plan_id,
            "routing_plan_version": self.routing_plan_version,
            "route_tier": self.route_tier,
            "route_decision_id": self.route_decision_id,
            "route_epoch_id": self.route_epoch_id,
            "turn_route_key": self.turn_route_key,
            "cache_epoch": self.cache_epoch,
            "task_family": self.task_family,
            "routing_mode": self.routing_mode,
            "switch_reason": self.switch_reason,
            "step_id": self.step_id,
        }


@dataclass(frozen=True)
class EndpointRouteDecision:
    """One endpoint decision for an already-selected model."""

    logical_model: str
    logical_version: str
    provider: str
    model: str
    model_version: str = ""
    endpoint_id: str = ""
    selection_reason: str = ""
    signal_at: float = 0.0
    signal_source: str = ""
    pooled: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "logical_model",
            "logical_version",
            "provider",
            "model",
            "model_version",
            "endpoint_id",
            "selection_reason",
            "signal_source",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(self, "signal_at", max(
            0.0, float(self.signal_at)))
        object.__setattr__(self, "pooled", bool(self.pooled))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "logical_model": self.logical_model,
            "logical_version": self.logical_version,
            "provider": self.provider,
            "model": self.model,
            "model_version": self.model_version,
            "endpoint_id": self.endpoint_id,
            "selection_reason": self.selection_reason,
            "signal_at": self.signal_at,
            "signal_source": self.signal_source,
            "pooled": self.pooled,
        }


__all__ = [
    "AdaptiveEndpointSelectionPolicy",
    "EndpointRouteDecision",
    "ModelAlias",
    "ModelRouteCandidate",
    "ModelRouteDecision",
    "ModelRouteRejection",
    "ModelRouteTarget",
]
