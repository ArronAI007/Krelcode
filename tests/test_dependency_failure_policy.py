"""Risk-aware Gateway dependency failure behavior."""

from __future__ import annotations

from krelcode.contracts.application import RiskLevel
from krelcode.contracts.dependency_policy import (
    DependencyFailureMode,
    DependencyKind,
    default_dependency_failure_policy,
)


def test_dependency_failure_modes_are_risk_specific() -> None:
    policy = default_dependency_failure_policy(strict=False)

    assert policy.resolve(
        DependencyKind.AUDIT, RiskLevel.LOW
    ) is DependencyFailureMode.CONTINUE_WITH_EVIDENCE
    assert policy.resolve(
        DependencyKind.AUDIT, RiskLevel.HIGH
    ) is DependencyFailureMode.FAIL_CLOSED
    assert policy.resolve(
        DependencyKind.OBSERVABILITY, RiskLevel.CRITICAL
    ) is DependencyFailureMode.CONTINUE_WITH_EVIDENCE
    assert policy.resolve(
        DependencyKind.DERIVED_VIEW, RiskLevel.MEDIUM
    ) is DependencyFailureMode.READ_AUTHORITATIVE_ONLY


def test_strict_policy_keeps_authorization_fail_closed() -> None:
    policy = default_dependency_failure_policy(strict=True)

    for dependency in (
        DependencyKind.AUTHENTICATION,
        DependencyKind.POLICY,
        DependencyKind.QUOTA,
        DependencyKind.AUDIT,
        DependencyKind.APPROVAL,
    ):
        assert policy.resolve(
            dependency,
            RiskLevel.LOW,
            enterprise_mode=True,
        ) is DependencyFailureMode.FAIL_CLOSED
