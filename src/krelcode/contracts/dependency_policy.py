"""Risk-aware behavior when Gateway dependencies are unavailable."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .application import RiskLevel


class DependencyKind(str, Enum):
    AUTHENTICATION = "authentication"
    POLICY = "policy"
    QUOTA = "quota"
    AUDIT = "audit"
    APPROVAL = "approval"
    OBSERVABILITY = "observability"
    METRICS = "metrics"
    DERIVED_VIEW = "derived_view"
    REGISTRY = "registry"


class DependencyFailureMode(str, Enum):
    FAIL_CLOSED = "fail_closed"
    CONTINUE_WITH_EVIDENCE = "continue_with_evidence"
    REQUIRE_APPROVAL = "require_approval"
    READ_AUTHORITATIVE_ONLY = "read_authoritative_only"


_RISK_ORDER = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.CRITICAL: 3,
}


@dataclass(frozen=True)
class DependencyFailureRule:
    dependency: DependencyKind | str
    mode: DependencyFailureMode | str
    minimum_risk: RiskLevel | str = RiskLevel.LOW

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "dependency", DependencyKind(self.dependency))
        object.__setattr__(self, "mode", DependencyFailureMode(self.mode))
        object.__setattr__(
            self, "minimum_risk", RiskLevel(self.minimum_risk))

    def matches(self, risk: RiskLevel | str) -> bool:
        return (
            _RISK_ORDER[RiskLevel(risk)]
            >= _RISK_ORDER[RiskLevel(self.minimum_risk)]
        )


@dataclass(frozen=True)
class DependencyFailurePolicy:
    """Ordered rules; the most specific matching risk rule wins."""

    rules: tuple[DependencyFailureRule, ...] = ()
    default_mode: DependencyFailureMode | str = (
        DependencyFailureMode.CONTINUE_WITH_EVIDENCE)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", tuple(self.rules))
        object.__setattr__(
            self, "default_mode", DependencyFailureMode(self.default_mode))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def resolve(
        self,
        dependency: DependencyKind | str,
        risk: RiskLevel | str,
        *,
        enterprise_mode: bool = False,
    ) -> DependencyFailureMode:
        selected = DependencyKind(dependency)
        matches = [
            rule for rule in self.rules
            if rule.dependency is selected and rule.matches(risk)
        ]
        if matches:
            selected_rule = max(
                matches,
                key=lambda item: _RISK_ORDER[RiskLevel(item.minimum_risk)],
            )
            return DependencyFailureMode(selected_rule.mode)
        if enterprise_mode and selected in {
            DependencyKind.POLICY,
            DependencyKind.QUOTA,
            DependencyKind.AUDIT,
            DependencyKind.APPROVAL,
            DependencyKind.AUTHENTICATION,
        }:
            return DependencyFailureMode.FAIL_CLOSED
        return DependencyFailureMode(self.default_mode)

    def to_dict(self) -> dict[str, object]:
        return {
            "default_mode": DependencyFailureMode(self.default_mode).value,
            "rules": [
                {
                    "dependency": DependencyKind(rule.dependency).value,
                    "mode": DependencyFailureMode(rule.mode).value,
                    "minimum_risk": RiskLevel(rule.minimum_risk).value,
                }
                for rule in self.rules
            ],
            "metadata": dict(self.metadata),
        }


def default_dependency_failure_policy(
    *,
    strict: bool,
) -> DependencyFailurePolicy:
    if strict:
        return DependencyFailurePolicy(
            rules=tuple(
                DependencyFailureRule(
                    dependency,
                    DependencyFailureMode.FAIL_CLOSED,
                )
                for dependency in (
                    DependencyKind.AUTHENTICATION,
                    DependencyKind.POLICY,
                    DependencyKind.QUOTA,
                    DependencyKind.AUDIT,
                    DependencyKind.APPROVAL,
                )
            ) + (
                DependencyFailureRule(
                    DependencyKind.OBSERVABILITY,
                    DependencyFailureMode.CONTINUE_WITH_EVIDENCE,
                ),
                DependencyFailureRule(
                    DependencyKind.METRICS,
                    DependencyFailureMode.CONTINUE_WITH_EVIDENCE,
                ),
                DependencyFailureRule(
                    DependencyKind.DERIVED_VIEW,
                    DependencyFailureMode.READ_AUTHORITATIVE_ONLY,
                ),
            ),
            metadata={"profile": "strict"},
        )
    return DependencyFailurePolicy(
        rules=(
            DependencyFailureRule(
                DependencyKind.AUTHENTICATION,
                DependencyFailureMode.FAIL_CLOSED,
            ),
            DependencyFailureRule(
                DependencyKind.POLICY,
                DependencyFailureMode.FAIL_CLOSED,
                minimum_risk=RiskLevel.HIGH,
            ),
            DependencyFailureRule(
                DependencyKind.QUOTA,
                DependencyFailureMode.FAIL_CLOSED,
                minimum_risk=RiskLevel.HIGH,
            ),
            DependencyFailureRule(
                DependencyKind.AUDIT,
                DependencyFailureMode.FAIL_CLOSED,
                minimum_risk=RiskLevel.HIGH,
            ),
            DependencyFailureRule(
                DependencyKind.APPROVAL,
                DependencyFailureMode.FAIL_CLOSED,
                minimum_risk=RiskLevel.HIGH,
            ),
            DependencyFailureRule(
                DependencyKind.DERIVED_VIEW,
                DependencyFailureMode.READ_AUTHORITATIVE_ONLY,
            ),
        ),
        metadata={"profile": "best_effort"},
    )


__all__ = [
    "DependencyFailureMode",
    "DependencyFailurePolicy",
    "DependencyFailureRule",
    "DependencyKind",
    "default_dependency_failure_policy",
]
