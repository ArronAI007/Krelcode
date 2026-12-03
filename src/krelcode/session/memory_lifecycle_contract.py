"""Pure lifecycle predicates used by memory models without import cycles."""

from __future__ import annotations

from krelcode.contracts.state_objects import StateObjectStatus


def lifecycle_penalty(review_state: object, lifecycle_status: object) -> float:
    review = str(getattr(review_state, "value", review_state))
    status = StateObjectStatus(lifecycle_status)
    if review == "needs_review":
        return 0.75
    if review == "quarantined":
        return 2.0
    if status is StateObjectStatus.STALE:
        return 0.35
    if status in {
        StateObjectStatus.ARCHIVED,
        StateObjectStatus.SUPERSEDED,
        StateObjectStatus.READ_BLOCKED,
        StateObjectStatus.LEGAL_HOLD,
        StateObjectStatus.DELETED,
    }:
        return 3.0
    return 0.0


def lifecycle_readable(lifecycle_status: object) -> bool:
    return StateObjectStatus(lifecycle_status) in {
        StateObjectStatus.ACTIVE,
        StateObjectStatus.STALE,
    }


__all__ = ["lifecycle_penalty", "lifecycle_readable"]
