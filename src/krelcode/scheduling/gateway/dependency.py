"""Shared dependency failure evaluation for Gateway layers."""

from __future__ import annotations

from collections.abc import Sequence

from krelcode.contracts.application import RiskLevel
from krelcode.contracts.dependency_policy import DependencyFailureMode, DependencyFailurePolicy, DependencyKind


def blocking_dependency_reason(
    policy: DependencyFailurePolicy,
    checks: Sequence[tuple[DependencyKind, bool, str]],
    *,
    risk: RiskLevel | str,
    strict_policy: bool,
    prefix: str = "gateway dependency unavailable",
) -> str:
    for dependency, available, label in checks:
        if available:
            continue
        mode = policy.resolve(
            dependency,
            risk,
            strict_policy=strict_policy,
        )
        if mode in {
            DependencyFailureMode.FAIL_CLOSED,
            DependencyFailureMode.REQUIRE_APPROVAL,
        }:
            return f"{prefix}: {label}"
    return ""


__all__ = ["blocking_dependency_reason"]
