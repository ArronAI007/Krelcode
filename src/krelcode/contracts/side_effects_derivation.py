"""Derivations over ``side_effects`` contracts."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Sequence
from .side_effects import SideEffectCommitPhase, SideEffectCommitProtocolError, SideEffectIdempotencyCapability, SideEffectReplayDecision, SideEffectStatus, SideEffectSubmissionCertainty, TaskSideEffectRecord

__all__ = [
    "advance_side_effect_commit_phase",
    "evaluate_side_effect_replay",
]

def _idempotency_scope_valid(scope: str, task_id: str) -> bool:
    """接受任务作用域或工具显式声明的稳定作用域（``scope:<label>``）。"""
    if scope in {"*", task_id, f"task:{task_id}"}:
        return True
    return scope.startswith("scope:") and len(scope) > len("scope:")


def evaluate_side_effect_replay(
    side_effects: Sequence[TaskSideEffectRecord],
) -> SideEffectReplayDecision:
    """Fail closed unless prior effects are proven safe to replay."""
    blocking: list[str] = []
    reasons: list[str] = []
    for effect in side_effects:
        status = SideEffectStatus(effect.status)
        if status in {
            SideEffectStatus.NOT_APPLIED,
            SideEffectStatus.COMPENSATED,
        }:
            continue
        if status is SideEffectStatus.COMMITTED:
            capability = SideEffectIdempotencyCapability(
                effect.idempotency_capability)
            scope = effect.idempotency_scope
            scope_valid = _idempotency_scope_valid(scope, effect.task_id)
            phase = SideEffectCommitPhase(effect.commit_phase)
            receipt_proven = bool(
                capability is not SideEffectIdempotencyCapability.NONE
                and effect.idempotency_key
                and scope_valid
                and effect.capability_verified_at > 0
                and effect.provider_receipt_id
                and effect.provider_receipt_digest
                and effect.submission_certainty
                is SideEffectSubmissionCertainty.CONFIRMED
            )
            checkpoint_order_proven = _side_effect_checkpoint_order_proven(
                effect, phase)
            if receipt_proven and checkpoint_order_proven:
                continue
            reasons.append(
                f"{effect.resource or effect.kind}:"
                f"{status.value}:unverified-submission")
        else:
            reasons.append(f"{effect.resource or effect.kind}:{status.value}")
        blocking.append(effect.effect_id)
    if blocking:
        return SideEffectReplayDecision(
            allowed=False,
            reason=(
                "side-effect replay requires verified submission and "
                "checkpoint evidence: "
                + "; ".join(reasons[:8])
            ),
            blocking_effect_ids=tuple(blocking),
        )
    return SideEffectReplayDecision(allowed=True)

def advance_side_effect_commit_phase(
    effect: TaskSideEffectRecord,
    target: SideEffectCommitPhase | str,
    *,
    checkpoint_id: str = "",
    receipt_id: str = "",
    receipt_digest: str = "",
    submission_certainty: SideEffectSubmissionCertainty | str | None = None,
) -> TaskSideEffectRecord:
    """Advance one effect through the explicit submission/checkpoint protocol."""
    current = SideEffectCommitPhase(effect.commit_phase)
    resolved = SideEffectCommitPhase(target)
    if current is resolved:
        return effect
    allowed = {
        SideEffectCommitPhase.PREPARED: {
            SideEffectCommitPhase.PRE_CHECKPOINT_SAVED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.PRE_CHECKPOINT_SAVED: {
            SideEffectCommitPhase.SUBMITTED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.SUBMITTED: {
            SideEffectCommitPhase.RECEIPT_RECORDED,
            SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.RECEIPT_RECORDED: {
            SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.POST_CHECKPOINT_SAVED: {
            SideEffectCommitPhase.STATE_COMMITTED,
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.STATE_COMMITTED: {
            SideEffectCommitPhase.RECONCILED,
        },
        SideEffectCommitPhase.RECONCILED: set(),
    }
    if resolved not in allowed[current]:
        raise SideEffectCommitProtocolError(
            f"side effect {effect.effect_id} cannot move from "
            f"{current.value} to {resolved.value}")
    updates: dict[str, Any] = {"commit_phase": resolved}
    if resolved is SideEffectCommitPhase.PRE_CHECKPOINT_SAVED:
        checkpoint = checkpoint_id or effect.pre_effect_checkpoint_id
        if not checkpoint:
            raise SideEffectCommitProtocolError(
                "pre-effect checkpoint id is required before submission")
        updates["pre_effect_checkpoint_id"] = checkpoint
    elif resolved is SideEffectCommitPhase.SUBMITTED:
        if not effect.pre_effect_checkpoint_id:
            raise SideEffectCommitProtocolError(
                "submission requires a saved pre-effect checkpoint")
        updates["submission_certainty"] = SideEffectSubmissionCertainty(
            submission_certainty
            if submission_certainty is not None
            else SideEffectSubmissionCertainty.UNKNOWN
        )
    elif resolved is SideEffectCommitPhase.RECEIPT_RECORDED:
        if not effect.pre_effect_checkpoint_id:
            raise SideEffectCommitProtocolError(
                "receipt cannot be recorded without a pre-effect checkpoint")
        provider_receipt_id = receipt_id or effect.provider_receipt_id
        provider_receipt_digest = (
            receipt_digest or effect.provider_receipt_digest)
        if not provider_receipt_id or not provider_receipt_digest:
            raise SideEffectCommitProtocolError(
                "provider receipt id and digest are required")
        updates.update({
            "provider_receipt_id": provider_receipt_id,
            "provider_receipt_digest": provider_receipt_digest,
            "submission_certainty": SideEffectSubmissionCertainty.CONFIRMED,
        })
    elif resolved is SideEffectCommitPhase.POST_CHECKPOINT_SAVED:
        checkpoint = checkpoint_id or effect.post_effect_checkpoint_id
        if not effect.pre_effect_checkpoint_id:
            raise SideEffectCommitProtocolError(
                "post-effect checkpoint requires a pre-effect checkpoint")
        if not checkpoint:
            raise SideEffectCommitProtocolError(
                "post-effect checkpoint id is required")
        updates["post_effect_checkpoint_id"] = checkpoint
    elif resolved is SideEffectCommitPhase.STATE_COMMITTED:
        if not effect.post_effect_checkpoint_id:
            raise SideEffectCommitProtocolError(
                "state cannot be committed before the post-effect checkpoint")
    elif resolved is SideEffectCommitPhase.RECONCILED:
        if not effect.authoritative_query:
            raise SideEffectCommitProtocolError(
                "reconciliation requires an authoritative query")
        if not effect.authoritative_result:
            raise SideEffectCommitProtocolError(
                "reconciliation requires an authoritative result")
        if effect.status is SideEffectStatus.UNKNOWN:
            raise SideEffectCommitProtocolError(
                "unknown effects cannot be marked reconciled")
        if submission_certainty is not None:
            updates["submission_certainty"] = (
                SideEffectSubmissionCertainty(submission_certainty))
        if receipt_id:
            updates["provider_receipt_id"] = receipt_id
        if receipt_digest:
            updates["provider_receipt_digest"] = receipt_digest
    return replace(effect, **updates)

def _side_effect_checkpoint_order_proven(
    effect: TaskSideEffectRecord,
    phase: SideEffectCommitPhase,
) -> bool:
    if phase in {
        SideEffectCommitPhase.RECEIPT_RECORDED,
        SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
        SideEffectCommitPhase.STATE_COMMITTED,
    }:
        return bool(
            effect.pre_effect_checkpoint_id
            and effect.post_effect_checkpoint_id
        )
    if phase is SideEffectCommitPhase.RECONCILED:
        return bool(
            effect.authoritative_query
            and effect.authoritative_result
            and effect.authoritative_result.get("authoritative") is True
        )
    return False
