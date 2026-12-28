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
