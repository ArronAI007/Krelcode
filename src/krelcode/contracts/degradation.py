"""Structured records for capability, permission or quality degradation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


MODEL_DEGRADATION_TOKEN_USAGE_RATIO = 0.70
LOW_PRIORITY_MODEL_DEGRADATION_TOKEN_USAGE_RATIO = 0.50


def model_degradation_threshold(
    priority: str = "normal",
    scheduling_class: str = "normal",
) -> float:
    """Low/background work degrades earlier to protect interactive headroom."""
    normalized_priority = str(priority or "").strip().lower()
    normalized_class = str(scheduling_class or "").strip().lower()
    if (
        normalized_priority == "low"
        or normalized_class == "background"
    ):
        return LOW_PRIORITY_MODEL_DEGRADATION_TOKEN_USAGE_RATIO
    return MODEL_DEGRADATION_TOKEN_USAGE_RATIO


class DegradationLevel(str, Enum):
    """Ordered runtime degradation ladder (least disruptive first)."""

    NORMAL = "normal"
    MODEL_FALLBACK = "model_fallback"
    FEATURE_REDUCTION = "feature_reduction"
    HUMAN_APPROVAL = "human_approval"
    STALE_CACHE = "stale_cache"
    FAIL_CLOSED = "fail_closed"


DEGRADATION_ORDER = tuple(DegradationLevel)


@dataclass(frozen=True)
class FeatureDegradationProfile:
    """Runtime feature/tool reduction profile for L2 degradation."""

    name: str
    disabled_features: tuple[str, ...]
    disabled_tools: tuple[str, ...]


_OPTIONAL_FEATURES = (
    "browser",
    "web",
    "notebook",
    "database",
    "database_migration",
    "jobs",
    "mcp",
    "plugins",
    "skills",
    "lsp",
    "subagent",
    "workflow",
)
_OPTIONAL_TOOLS = (
    "web_fetch",
    "web_search",
    "browser_open",
    "browser_click",
    "browser_snapshot",
    "browser_download",
    "browser_close",
    "notebook_inspect",
    "notebook_edit",
    "notebook_create",
    "job_start",
    "job_output",
    "job_list",
    "job_kill",
    "migration_inspect",
    "migration_validate",
    "migration_create",
    "migration_action",
    "spawn_agent",
    "wait_agent",
    "agent_send",
    "agent_status",
    "agent_cancel",
)
FEATURE_DEGRADATION_PROFILES: Mapping[str, FeatureDegradationProfile] = MappingProxyType({
    "normal": FeatureDegradationProfile(
        name="normal", disabled_features=(), disabled_tools=()),
    "reduced": FeatureDegradationProfile(
        name="reduced",
        disabled_features=_OPTIONAL_FEATURES,
        disabled_tools=_OPTIONAL_TOOLS,
    ),
    "minimal": FeatureDegradationProfile(
        name="minimal",
        disabled_features=(
            *_OPTIONAL_FEATURES,
            "memory",
            "knowledge",
            "code_execution",
        ),
        disabled_tools=(
            *_OPTIONAL_TOOLS,
            "load_skill",
            "skill",
            "tool_search",
        ),
    ),
    "manual": FeatureDegradationProfile(
        name="manual",
        disabled_features=_OPTIONAL_FEATURES,
        disabled_tools=_OPTIONAL_TOOLS,
    ),
})


def feature_degradation_profile(name: str) -> FeatureDegradationProfile:
    normalized = str(name or "normal").strip().lower()
    profile = FEATURE_DEGRADATION_PROFILES.get(normalized)
    if profile is None:
        raise ValueError(
            f"未知 degradation_profile: {name!r} "
            f"(可用: {', '.join(sorted(FEATURE_DEGRADATION_PROFILES))})")
    return profile


def apply_feature_degradation(
    profile_name: str,
    features: frozenset[str],
    disabled_tools: frozenset[str],
) -> tuple[frozenset[str], frozenset[str]]:
    profile = feature_degradation_profile(profile_name)
    return (
        frozenset(features) - frozenset(profile.disabled_features),
        frozenset(disabled_tools) | frozenset(profile.disabled_tools),
    )


@dataclass(frozen=True)
class DegradationDecision:
    dimension: str
    from_artifact: str
    to_artifact: str
    reason: str
    capability_diff: tuple[str, ...] = ()
    permission_diff: tuple[str, ...] = ()
    quality_risk: str = ""
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "dimension", "from_artifact", "to_artifact", "reason",
            "quality_risk",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.dimension or not self.to_artifact:
            raise ValueError("DegradationDecision 缺少 dimension/to_artifact")
        object.__setattr__(
            self,
            "capability_diff",
            tuple(str(item) for item in self.capability_diff),
        )
        object.__setattr__(
            self,
            "permission_diff",
            tuple(str(item) for item in self.permission_diff),
        )
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "dimension": self.dimension,
            "from_artifact": self.from_artifact,
            "to_artifact": self.to_artifact,
            "reason": self.reason,
            "capability_diff": list(self.capability_diff),
            "permission_diff": list(self.permission_diff),
            "quality_risk": self.quality_risk,
            "evidence": dict(self.evidence),
        }


class ResourcePressureAction(str, Enum):
    """Ordered action emitted by the unified resource pressure controller."""

    STABLE = "stable"
    MICROCOMPACT = "microcompact"
    STRUCTURED_COMPACT = "structured_compact"
    MODEL_FALLBACK = "model_fallback"
    FEATURE_REDUCTION = "feature_reduction"
    HUMAN_APPROVAL = "human_approval"
    STALE_CACHE = "stale_cache"
    PARTIAL_DELIVERY = "partial_delivery"
    FAIL_CLOSED = "fail_closed"


@dataclass(frozen=True)
class ResourcePressurePolicy:
    """Unified threshold/configuration for context and budget pressure."""

    trigger_ratio: float = 0.70
    low_priority_trigger_ratio: float = 0.50
    critical_ratio: float = 0.90
    hard_ratio: float = 1.0
    max_compaction_rounds: int = 2
    dynamic_degradation: bool = True
    allow_stale_cache: bool = False

    def __post_init__(self) -> None:
        for name in ("trigger_ratio", "low_priority_trigger_ratio",
                     "critical_ratio", "hard_ratio"):
            value = min(2.0, max(0.05, float(getattr(self, name))))
            object.__setattr__(self, name, value)
        object.__setattr__(
            self, "max_compaction_rounds",
            max(0, int(self.max_compaction_rounds)))
        object.__setattr__(
            self, "dynamic_degradation", bool(self.dynamic_degradation))
        object.__setattr__(
            self, "allow_stale_cache", bool(self.allow_stale_cache))

    def to_dict(self) -> dict[str, object]:
        return {
            "trigger_ratio": self.trigger_ratio,
            "low_priority_trigger_ratio": self.low_priority_trigger_ratio,
            "critical_ratio": self.critical_ratio,
            "hard_ratio": self.hard_ratio,
            "max_compaction_rounds": self.max_compaction_rounds,
            "dynamic_degradation": self.dynamic_degradation,
            "allow_stale_cache": self.allow_stale_cache,
        }


@dataclass(frozen=True)
class ResourcePressureSnapshot:
    """Content-light pressure ratios for one step evaluation."""

    pressure_ratio: float = 0.0
    dominant_dimension: str = ""
    context_ratio: float = 0.0
    token_ratio: float = 0.0
    cost_ratio: float = 0.0
    elapsed_ratio: float = 0.0
    step_ratio: float = 0.0
    tool_ratio: float = 0.0
    retry_ratio: float = 0.0
    failure_rate: float = 0.0
    trigger_ratio: float = 0.70
    critical_ratio: float = 0.90
    hard_ratio: float = 1.0
    exhausted: bool = False

    def __post_init__(self) -> None:
        for name in (
            "pressure_ratio", "context_ratio", "token_ratio", "cost_ratio",
            "elapsed_ratio", "step_ratio", "tool_ratio", "retry_ratio",
            "failure_rate", "trigger_ratio", "critical_ratio", "hard_ratio",
        ):
            object.__setattr__(
                self, name,
                round(min(9.9999, max(0.0, float(getattr(self, name)))), 4))
        object.__setattr__(
            self, "dominant_dimension",
            str(self.dominant_dimension or "").strip())
        object.__setattr__(self, "exhausted", bool(self.exhausted))

    def to_dict(self) -> dict[str, object]:
        return {
            "pressure_ratio": self.pressure_ratio,
            "dominant_dimension": self.dominant_dimension,
            "context_ratio": self.context_ratio,
            "token_ratio": self.token_ratio,
            "cost_ratio": self.cost_ratio,
            "elapsed_ratio": self.elapsed_ratio,
            "step_ratio": self.step_ratio,
            "tool_ratio": self.tool_ratio,
            "retry_ratio": self.retry_ratio,
            "failure_rate": self.failure_rate,
            "trigger_ratio": self.trigger_ratio,
            "critical_ratio": self.critical_ratio,
            "hard_ratio": self.hard_ratio,
            "exhausted": self.exhausted,
        }


@dataclass(frozen=True)
class ResourcePressureDecision:
    """One observable decision in the resource-pressure ladder."""

    action: ResourcePressureAction | str
    degradation_level: DegradationLevel | str
    reason: str
    snapshot: ResourcePressureSnapshot
    compaction_changed: bool = False
    headroom_restored: bool = False
    requires_user: bool = False
    stop: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "action", ResourcePressureAction(self.action))
        object.__setattr__(
            self, "degradation_level", DegradationLevel(self.degradation_level))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self, "compaction_changed", bool(self.compaction_changed))
        object.__setattr__(
            self, "headroom_restored", bool(self.headroom_restored))
        object.__setattr__(
            self, "requires_user", bool(self.requires_user))
        object.__setattr__(self, "stop", bool(self.stop))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "action": ResourcePressureAction(self.action).value,
            "degradation_level": DegradationLevel(
                self.degradation_level).value,
            "reason": self.reason,
            "snapshot": self.snapshot.to_dict(),
            "compaction_changed": self.compaction_changed,
            "headroom_restored": self.headroom_restored,
            "requires_user": self.requires_user,
            "stop": self.stop,
            "metadata": dict(self.metadata),
        }


__all__ = [
    "DEGRADATION_ORDER",
    "DegradationDecision",
    "DegradationLevel",
    "FEATURE_DEGRADATION_PROFILES",
    "LOW_PRIORITY_MODEL_DEGRADATION_TOKEN_USAGE_RATIO",
    "MODEL_DEGRADATION_TOKEN_USAGE_RATIO",
    "model_degradation_threshold",
    "FeatureDegradationProfile",
    "apply_feature_degradation",
    "feature_degradation_profile",
]
