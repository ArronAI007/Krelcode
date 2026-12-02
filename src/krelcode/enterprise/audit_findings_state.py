"""Valid audit Finding disposition transitions."""

from __future__ import annotations

from ..contracts.audit import (
    AuditConfidence,
    AuditDispositionStatus as Status,
    AuditSeverity,
)


DISPOSITION_TRANSITIONS: dict[Status, set[Status]] = {
    Status.OPEN: {
        Status.INVESTIGATING,
        Status.CLOSED,
    },
    Status.INVESTIGATING: {
        Status.REMEDIATING,
        Status.CLOSED,
    },
    Status.REMEDIATING: {
        Status.REMEDIATED,
        Status.INVESTIGATING,
    },
    Status.REMEDIATED: {
        Status.VERIFIED,
        Status.REMEDIATING,
    },
    Status.VERIFIED: {
        Status.CLOSED,
    },
    Status.CLOSED: set(),
}


def severity_rank(value: AuditSeverity | str) -> int:
    return (
        AuditSeverity.INFO,
        AuditSeverity.LOW,
        AuditSeverity.MEDIUM,
        AuditSeverity.HIGH,
        AuditSeverity.CRITICAL,
    ).index(AuditSeverity(value))


def confidence_rank(value: AuditConfidence | str) -> int:
    return (
        AuditConfidence.LOW,
        AuditConfidence.MEDIUM,
        AuditConfidence.HIGH,
    ).index(AuditConfidence(value))


__all__ = [
    "DISPOSITION_TRANSITIONS",
    "confidence_rank",
    "severity_rank",
]
