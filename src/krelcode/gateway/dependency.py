"""Shared dependency failure evaluation for Gateway layers."""

from __future__ import annotations

from collections.abc import Sequence

from ..contracts.application import RiskLevel
from ..contracts.dependency_policy import (
    DependencyFailureMode,
    DependencyFailurePolicy,
    DependencyKind,
)


def blocking_dependency_reason(
    policy: DependencyFailurePolicy,
    checks: Sequence[tuple[DependencyKind, bool, str]],
    *,
    risk: RiskLevel | str,
    enterprise_mode: bool,
    prefix: str = "gateway dependency unavailable",
) -> str:
    for dependency, available, label in checks:
        if available:
            continue
        mode = policy.resolve(
            dependency,
            risk,
            enterprise_mode=enterprise_mode,
        )
        if mode in {
            DependencyFailureMode.FAIL_CLOSED,
            DependencyFailureMode.REQUIRE_APPROVAL,
        }:
            return f"{prefix}: {label}"
    return ""


__all__ = ["blocking_dependency_reason"]
