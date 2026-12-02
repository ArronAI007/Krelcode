"""Outcome authority grants, consumption and audit contracts."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol

from .outcome import BusinessOutcome, OutcomeStatus, OutcomeUseContext


class OutcomeAuthorityStatus(str, Enum):
    ACTIVE = "active"
    CONSUMED = "consumed"
    REVOKED = "revoked"
    EXPIRED = "expired"


@dataclass(frozen=True)
class OutcomeAuthorityGrant:
    grant_id: str
    task_id: str
    tenant_id: str
    issuer_id: str
    subject_id: str
    allowed_statuses: tuple[OutcomeStatus | str, ...]
    allowed_evidence_sources: tuple[str, ...] = ()
    allowed_verifier_ids: tuple[str, ...] = ()
    allowed_use_contexts: tuple[OutcomeUseContext | str, ...] = ()
    issued_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    revoked_at: float | None = None
    max_uses: int = 1
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "grant_id", "task_id", "tenant_id", "issuer_id", "subject_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.grant_id, self.task_id, self.tenant_id,
            self.issuer_id, self.subject_id,
        )):
            raise ValueError("OutcomeAuthorityGrant 缺少必要身份或作用域")
        statuses = tuple(
            dict.fromkeys(OutcomeStatus(item) for item in self.allowed_statuses)
        )
        if not statuses:
            raise ValueError("OutcomeAuthorityGrant.allowed_statuses 不能为空")
        object.__setattr__(self, "allowed_statuses", statuses)
        object.__setattr__(
            self,
            "allowed_evidence_sources",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.allowed_evidence_sources
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "allowed_use_contexts",
            tuple(dict.fromkeys(
                OutcomeUseContext(item)
                for item in self.allowed_use_contexts
            )),
        )
        object.__setattr__(
            self,
            "allowed_verifier_ids",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.allowed_verifier_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        if self.revoked_at is not None:
            object.__setattr__(
                self, "revoked_at", float(self.revoked_at))
        object.__setattr__(self, "max_uses", max(1, int(self.max_uses)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def status(
        self,
        *,
        uses: int = 0,
        now: float | None = None,
    ) -> OutcomeAuthorityStatus:
        current = time.time() if now is None else float(now)
        if self.revoked_at is not None:
            return OutcomeAuthorityStatus.REVOKED
        if self.expires_at > 0 and current >= self.expires_at:
            return OutcomeAuthorityStatus.EXPIRED
        if uses >= self.max_uses:
            return OutcomeAuthorityStatus.CONSUMED
        return OutcomeAuthorityStatus.ACTIVE

    def to_dict(self) -> dict[str, object]:
        return {
            "grant_id": self.grant_id,
            "task_id": self.task_id,
            "tenant_id": self.tenant_id,
            "issuer_id": self.issuer_id,
            "subject_id": self.subject_id,
            "allowed_statuses": [
                OutcomeStatus(item).value for item in self.allowed_statuses
            ],
            "allowed_evidence_sources": list(
                self.allowed_evidence_sources),
            "allowed_use_contexts": [
                OutcomeUseContext(item).value
                for item in self.allowed_use_contexts
            ],
            "allowed_verifier_ids": list(self.allowed_verifier_ids),
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
            "max_uses": self.max_uses,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class OutcomeAuthorityConsumption:
    consumption_id: str
    grant_id: str
    outcome_id: str
    task_id: str
    decision_digest: str
    consumed_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "consumption_id", "grant_id", "outcome_id",
            "task_id", "decision_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.consumption_id, self.grant_id, self.outcome_id,
            self.task_id, self.decision_digest,
        )):
            raise ValueError("OutcomeAuthorityConsumption 缺少必要字段")
        object.__setattr__(
            self, "consumed_at", max(0.0, float(self.consumed_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "consumption_id": self.consumption_id,
            "grant_id": self.grant_id,
            "outcome_id": self.outcome_id,
            "task_id": self.task_id,
            "decision_digest": self.decision_digest,
            "consumed_at": self.consumed_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class OutcomeAuthorityDecision:
    allowed: bool
    reasons: tuple[str, ...] = ()
    grant: OutcomeAuthorityGrant | None = None
    consumption: OutcomeAuthorityConsumption | None = None
    checked_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "reasons",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.reasons
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "checked_at", max(0.0, float(self.checked_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reasons": list(self.reasons),
            "grant": self.grant.to_dict() if self.grant is not None else None,
            "consumption": (
                self.consumption.to_dict()
                if self.consumption is not None else None),
            "checked_at": self.checked_at,
        }


@dataclass(frozen=True)
class OutcomeAuthorityAuditEvent:
    event_id: str
    action: str
    grant_id: str
    outcome_id: str
    actor_id: str
    task_id: str
    reason: str = ""
    recorded_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "event_id", "action", "grant_id", "outcome_id",
            "actor_id", "task_id", "reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.event_id or not self.action:
            raise ValueError("OutcomeAuthorityAuditEvent 缺少 event/action")
        object.__setattr__(
            self, "recorded_at", max(0.0, float(self.recorded_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "action": self.action,
            "grant_id": self.grant_id,
            "outcome_id": self.outcome_id,
            "actor_id": self.actor_id,
            "task_id": self.task_id,
            "reason": self.reason,
            "recorded_at": self.recorded_at,
            "metadata": dict(self.metadata),
        }


class OutcomeAuthorityConflict(RuntimeError):
    """A grant was consumed by another decision or idempotency key."""


class OutcomeAuthorityDenied(PermissionError):
    """A manual or delegated outcome did not satisfy its authority grant."""


class OutcomeAuthorityStorePort(Protocol):
    def put(self, grant: OutcomeAuthorityGrant) -> OutcomeAuthorityGrant: ...

    def get(self, grant_id: str) -> OutcomeAuthorityGrant | None: ...

    def revoke(
        self,
        grant_id: str,
        *,
        actor_id: str,
        reason: str,
        revoked_at: float | None = None,
    ) -> OutcomeAuthorityGrant: ...

    def consume(
        self,
        grant_id: str,
        outcome: BusinessOutcome,
        *,
        actor_id: str,
    ) -> OutcomeAuthorityDecision: ...

    def audit_events(self) -> tuple[OutcomeAuthorityAuditEvent, ...]: ...


def outcome_decision_digest(outcome: BusinessOutcome) -> str:
    payload = {
        "outcome_id": outcome.outcome_id,
        "task_id": outcome.task_id,
        "tenant_id": outcome.tenant_id,
        "status": OutcomeStatus(outcome.status).value,
        "acceptance_result_digest": outcome.acceptance_result_digest,
        "evidence_refs": list(outcome.evidence_refs),
        "verifier_id": outcome.verifier_id,
        "use_context": OutcomeUseContext(outcome.use_context).value,
        "artifact_ids": list(outcome.artifact_ids),
    }
    return hashlib.sha256(json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


__all__ = [
    "OutcomeAuthorityAuditEvent",
    "OutcomeAuthorityConflict",
    "OutcomeAuthorityDenied",
    "OutcomeAuthorityConsumption",
    "OutcomeAuthorityDecision",
    "OutcomeAuthorityGrant",
    "OutcomeAuthorityStatus",
    "OutcomeAuthorityStorePort",
    "outcome_decision_digest",
]
