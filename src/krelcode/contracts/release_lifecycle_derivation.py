"""Derivations over ``release_lifecycle`` contracts."""

from __future__ import annotations

import hashlib, json, time
from dataclasses import replace
from krelcode.contracts.evaluation_release import RolloutStage
from typing import Mapping
from .release_lifecycle import RELEASE_BATCH_TRANSITIONS, CanaryControlAction, CanaryControlDecision, ReleaseBatch, ReleaseBatchStatus, ReleaseCanaryPolicy, ReleaseLifecycleError, ReleaseStateTransition

__all__ = [
    "evaluate_canary_control",
    "transition_release_batch",
]

def transition_release_batch(
    batch: ReleaseBatch,
    target: ReleaseBatchStatus | str,
    *,
    actor: str,
    reason: str = "",
    evidence: Mapping[str, object] | None = None,
    traffic_percentage: float | None = None,
    now: float | None = None,
) -> tuple[ReleaseBatch, ReleaseStateTransition]:
    source = ReleaseBatchStatus(batch.status)
    selected = ReleaseBatchStatus(target)
    if (
        selected is not source
        and selected not in RELEASE_BATCH_TRANSITIONS[source]
    ):
        raise ReleaseLifecycleError(
            f"非法 Release 状态转换: {source.value} -> {selected.value}")
    timestamp = time.time() if now is None else float(now)
    stage = {
        ReleaseBatchStatus.PROPOSED: RolloutStage.SHADOW,
        ReleaseBatchStatus.ADMITTED: RolloutStage.SHADOW,
        ReleaseBatchStatus.APPROVED: RolloutStage.SHADOW,
        ReleaseBatchStatus.CANARY: RolloutStage.CANARY,
        ReleaseBatchStatus.ACTIVE: RolloutStage.FULL,
        ReleaseBatchStatus.ROLLED_BACK: RolloutStage.ROLLED_BACK,
        ReleaseBatchStatus.REJECTED: batch.stage,
    }[selected]
    percentage = (
        float(traffic_percentage)
        if traffic_percentage is not None
        else batch.canary_policy.traffic_percentage
        if selected is ReleaseBatchStatus.CANARY
        else 100.0 if selected is ReleaseBatchStatus.ACTIVE
        else 0.0 if selected is ReleaseBatchStatus.ROLLED_BACK
        else batch.traffic_percentage
    )
    updated = replace(
        batch,
        status=selected,
        stage=stage,
        traffic_percentage=min(100.0, max(0.0, percentage)),
        reason=str(reason or batch.reason),
        updated_at=timestamp,
        activated_at=(
            timestamp if selected is ReleaseBatchStatus.ACTIVE
            else batch.activated_at),
        rolled_back_at=(
            timestamp if selected is ReleaseBatchStatus.ROLLED_BACK
            else batch.rolled_back_at),
    )
    transition = ReleaseStateTransition(
        transition_id="release-transition-" + _digest({
            "batch": batch.batch_id,
            "from": source.value,
            "to": selected.value,
            "at": timestamp,
        })[:16],
        batch_id=batch.batch_id,
        from_status=source,
        to_status=selected,
        from_stage=batch.stage,
        to_stage=stage,
        actor=actor,
        reason=reason,
        evidence=evidence or {},
        at=timestamp,
    )
    return updated, transition

def evaluate_canary_control(
    policy: ReleaseCanaryPolicy,
    *,
    stage: RolloutStage | str,
    total: int,
    success_rate: float,
    error_rate: float,
    p95_latency_ms: float,
) -> CanaryControlDecision:
    current = RolloutStage(stage)
    metrics = {
        "total": float(max(0, int(total))),
        "success_rate": float(success_rate),
        "error_rate": float(error_rate),
        "p95_latency_ms": float(p95_latency_ms),
    }
    if total < policy.min_samples:
        return CanaryControlDecision(
            CanaryControlAction.HOLD,
            current,
            traffic_percentage=(
                policy.traffic_percentage
                if current is RolloutStage.CANARY
                else policy.gray_percentage
                if current is RolloutStage.GRAY else 100.0
            ),
            reason="insufficient canary samples",
            metrics=metrics,
        )
    if (
        success_rate < policy.rollback_on_success_rate_below
        or error_rate > policy.rollback_on_error_rate_above
        or p95_latency_ms > policy.rollback_on_p95_latency_ms_above
    ):
        return CanaryControlDecision(
            CanaryControlAction.ROLLBACK,
            current,
            next_stage=RolloutStage.ROLLED_BACK,
            traffic_percentage=0.0,
            reason="canary thresholds breached",
            metrics=metrics,
        )
    if current in {RolloutStage.CANARY, RolloutStage.SHADOW}:
        return CanaryControlDecision(
            CanaryControlAction.PROMOTE,
            current,
            next_stage=RolloutStage.GRAY,
            traffic_percentage=policy.gray_percentage,
            reason="canary thresholds passed",
            metrics=metrics,
        )
    if current is RolloutStage.GRAY:
        return CanaryControlDecision(
            CanaryControlAction.PROMOTE,
            current,
            next_stage=RolloutStage.FULL,
            traffic_percentage=100.0,
            reason="gray thresholds passed",
            metrics=metrics,
        )
    return CanaryControlDecision(
        CanaryControlAction.PROMOTE,
        current,
        next_stage=RolloutStage.FULL,
        traffic_percentage=100.0,
        reason="release already fully promoted",
        metrics=metrics,
    )

def _digest(value: object) -> str:
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
