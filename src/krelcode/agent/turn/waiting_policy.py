"""Select a wait execution strategy from duration, capability and risk."""

from __future__ import annotations

from typing import Mapping, Sequence

from ...contracts.environment import EnvironmentCapabilities
from ...contracts.waiting import (
    WaitExecutionDecision,
    WaitExecutionPolicy,
    WaitExecutionStrategy,
)


def decide_wait_execution(
    policy: WaitExecutionPolicy,
    *,
    wait_kind: str,
    deadline_at: float | None,
    now: float,
    capabilities: EnvironmentCapabilities | None,
    blocking_resources: Sequence[str] = (),
    unconfirmed_side_effects: Sequence[str] = (),
    metadata: Mapping[str, object] | None = None,
) -> WaitExecutionDecision:
    blockers = _strings(blocking_resources)
    side_effects = _strings(unconfirmed_side_effects)
    expected = (
        max(0.0, float(deadline_at) - float(now))
        if deadline_at is not None
        else policy.default_wait_seconds(wait_kind)
    )
    keep_cost = expected * policy.active_cost_per_second
    suspend_cost = (
        policy.snapshot_base_cost
        + policy.estimated_snapshot_mb * policy.snapshot_cost_per_mb
        + policy.cleanup_cost
        + policy.restore_cost
        + policy.failure_risk_cost
    )
    def decision(
        strategy: WaitExecutionStrategy,
        allowed: bool,
        reason: str,
    ) -> WaitExecutionDecision:
        return WaitExecutionDecision(
            strategy=strategy,
            allowed_to_suspend=allowed,
            reason=reason,
            expected_wait_seconds=expected,
            keep_cost=keep_cost,
            suspend_cost=suspend_cost,
            blocking_resources=blockers,
            unconfirmed_side_effects=side_effects,
            metadata=dict(metadata or {}),
        )
    if blockers:
        return decision(
            WaitExecutionStrategy.RUNNING, False,
            "active background work prevents suspend")
    if side_effects:
        return decision(
            WaitExecutionStrategy.RUNNING, False,
            "unconfirmed side effects prevent automatic suspend")
    if capabilities is None:
        return decision(
            WaitExecutionStrategy.RUNNING, False,
            "environment capabilities are unavailable")
    filesystem_recovery = bool(
        capabilities.supports_filesystem_snapshot
        or capabilities.supports_snapshots
    )
    process_recovery = bool(
        (
            capabilities.supports_process_pause
            or capabilities.supports_memory_snapshot
        )
        and capabilities.supports_service_resume
        and capabilities.supports_port_resume
        and (
            not capabilities.supports_secret_broker
            or capabilities.supports_credential_rebind
        )
    )
    if expected <= policy.short_wait_seconds:
        return decision(
            WaitExecutionStrategy.RUNNING, False,
            "short wait keeps the active environment")
    if (
        expected <= policy.medium_wait_seconds
        and process_recovery
        and keep_cost >= suspend_cost
    ):
        return decision(
            WaitExecutionStrategy.SHALLOW_SUSPEND, True,
            "medium wait with process resume capability")
    if not filesystem_recovery:
        return decision(
            WaitExecutionStrategy.RUNNING, False,
            "backend has no durable filesystem recovery capability")
    if keep_cost < suspend_cost:
        return decision(
            WaitExecutionStrategy.RUNNING, False,
            "suspend cost exceeds expected active cost")
    strategy = (
        WaitExecutionStrategy.DEEP_SUSPEND
        if expected > policy.medium_wait_seconds
        else WaitExecutionStrategy.WORKSPACE_ONLY
    )
    return decision(
        strategy,
        True,
        (
            "long wait uses a durable recovery snapshot"
            if strategy is WaitExecutionStrategy.DEEP_SUSPEND
            else "medium wait falls back to workspace reconstruction"
        ),
    )


def _strings(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))


__all__ = ["decide_wait_execution"]
