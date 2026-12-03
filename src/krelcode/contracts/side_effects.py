"""Side-effect identity, replay decisions and commit-phase protocol."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from .task_lifecycle import TaskErrorClass
from krelcode.contracts.task_lifecycle import TaskErrorInfo



def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


def _int(value: object, default: int = 0) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float = 0.0) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default

class SideEffectStatus(str, Enum):
    PENDING = "pending"
    COMMITTED = "committed"
    NOT_APPLIED = "not_applied"
    UNKNOWN = "unknown"
    COMPENSATED = "compensated"
    COMPENSATION_FAILED = "compensation_failed"


class SideEffectIdempotencyCapability(str, Enum):
    NONE = "none"
    REQUEST_KEY = "request_key"
    NATIVE = "native"


class SideEffectSubmissionCertainty(str, Enum):
    NOT_SUBMITTED = "not_submitted"
    CONFIRMED = "confirmed"
    UNKNOWN = "unknown"


class SideEffectCommitPhase(str, Enum):
    PREPARED = "prepared"
    PRE_CHECKPOINT_SAVED = "pre_checkpoint_saved"
    SUBMITTED = "submitted"
    RECEIPT_RECORDED = "receipt_recorded"
    POST_CHECKPOINT_SAVED = "post_checkpoint_saved"
    STATE_COMMITTED = "state_committed"
    RECONCILED = "reconciled"


class SideEffectCommitProtocolError(ValueError):
    """A side effect tried to claim a state that its evidence does not prove."""


@dataclass(frozen=True)
class TaskSideEffectRecord:
    effect_id: str
    task_id: str
    kind: str
    resource: str
    status: SideEffectStatus | str = SideEffectStatus.UNKNOWN
    idempotency_key: str = ""
    attempt_id: str = ""
    request_digest: str = ""
    recorded_at: float = field(default_factory=time.time)
    compensation: str = ""
    external_object_id: str = ""
    external_object_type: str = ""
    external_system: str = ""
    authoritative_query: Mapping[str, object] = field(default_factory=dict)
    authoritative_result: Mapping[str, object] = field(default_factory=dict)
    preflight: Mapping[str, object] = field(default_factory=dict)
    evidence: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)
    idempotency_capability: SideEffectIdempotencyCapability | str = (
        SideEffectIdempotencyCapability.NONE)
    idempotency_scope: str = ""
    capability_verified_at: float = 0.0
    submission_certainty: SideEffectSubmissionCertainty | str = (
        SideEffectSubmissionCertainty.UNKNOWN)
    provider_receipt_id: str = ""
    provider_receipt_digest: str = ""
    pre_effect_checkpoint_id: str = ""
    post_effect_checkpoint_id: str = ""
    commit_phase: SideEffectCommitPhase | str = (
        SideEffectCommitPhase.PREPARED)

    def __post_init__(self) -> None:
        for name in (
            "effect_id", "task_id", "kind", "resource", "compensation",
            "idempotency_key", "idempotency_scope",
            "provider_receipt_id", "provider_receipt_digest",
            "pre_effect_checkpoint_id", "post_effect_checkpoint_id",
            "attempt_id", "request_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        for name in (
            "external_object_id", "external_object_type", "external_system",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.idempotency_key:
            object.__setattr__(
                self,
                "idempotency_key",
                "effect-" + hashlib.sha256(
                    f"{self.task_id}:{self.kind}:{self.resource}:"
                    f"{self.request_digest}:{self.effect_id}"
                    .encode("utf-8")
                ).hexdigest()[:24],
            )
        if not self.effect_id:
            object.__setattr__(
                self,
                "effect_id",
                "effect-" + hashlib.sha256(
                    self.idempotency_key.encode("utf-8")
                ).hexdigest()[:16],
            )
        if not self.attempt_id:
            object.__setattr__(
                self,
                "attempt_id",
                "attempt-" + hashlib.sha256(
                    f"{self.effect_id}:{self.status}".encode("utf-8")
                ).hexdigest()[:16],
            )
        object.__setattr__(self, "status", SideEffectStatus(self.status))
        object.__setattr__(
            self,
            "idempotency_capability",
            SideEffectIdempotencyCapability(self.idempotency_capability),
        )
        object.__setattr__(
            self,
            "submission_certainty",
            SideEffectSubmissionCertainty(self.submission_certainty),
        )
        object.__setattr__(
            self,
            "commit_phase",
            SideEffectCommitPhase(self.commit_phase),
        )
        object.__setattr__(
            self,
            "capability_verified_at",
            max(0.0, float(self.capability_verified_at)),
        )
        object.__setattr__(
            self, "recorded_at", max(0.0, float(self.recorded_at)))
        object.__setattr__(
            self, "preflight", MappingProxyType(dict(self.preflight)))
        object.__setattr__(
            self,
            "authoritative_query",
            MappingProxyType(dict(self.authoritative_query)),
        )
        object.__setattr__(
            self,
            "authoritative_result",
            MappingProxyType(dict(self.authoritative_result)),
        )
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "effect_id": self.effect_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "resource": self.resource,
            "status": SideEffectStatus(self.status).value,
            "idempotency_key": self.idempotency_key,
            "idempotency_capability": (
                SideEffectIdempotencyCapability(
                    self.idempotency_capability).value),
            "idempotency_scope": self.idempotency_scope,
            "capability_verified_at": self.capability_verified_at,
            "submission_certainty": (
                SideEffectSubmissionCertainty(
                    self.submission_certainty).value),
            "provider_receipt_id": self.provider_receipt_id,
            "provider_receipt_digest": self.provider_receipt_digest,
            "pre_effect_checkpoint_id": self.pre_effect_checkpoint_id,
            "post_effect_checkpoint_id": self.post_effect_checkpoint_id,
            "commit_phase": SideEffectCommitPhase(
                self.commit_phase).value,
            "attempt_id": self.attempt_id,
            "request_digest": self.request_digest,
            "recorded_at": self.recorded_at,
            "compensation": self.compensation,
            "external_object_id": self.external_object_id,
            "external_object_type": self.external_object_type,
            "external_system": self.external_system,
            "authoritative_query": dict(self.authoritative_query),
            "authoritative_result": dict(self.authoritative_result),
            "preflight": dict(self.preflight),
            "evidence": dict(self.evidence),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: object) -> "TaskSideEffectRecord":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            effect_id=str(value.get("effect_id") or ""),
            task_id=str(value.get("task_id") or ""),
            kind=str(value.get("kind") or ""),
            resource=str(value.get("resource") or ""),
            status=str(value.get("status") or "committed"),
            idempotency_key=str(value.get("idempotency_key") or ""),
            idempotency_capability=str(
                value.get("idempotency_capability") or "none"),
            idempotency_scope=str(
                value.get("idempotency_scope") or ""),
            capability_verified_at=_float(
                value.get("capability_verified_at"), 0.0),
            submission_certainty=str(
                value.get("submission_certainty") or "unknown"),
            provider_receipt_id=str(
                value.get("provider_receipt_id") or ""),
            provider_receipt_digest=str(
                value.get("provider_receipt_digest") or ""),
            pre_effect_checkpoint_id=str(
                value.get("pre_effect_checkpoint_id") or ""),
            post_effect_checkpoint_id=str(
                value.get("post_effect_checkpoint_id") or ""),
            commit_phase=str(value.get("commit_phase") or "prepared"),
            attempt_id=str(value.get("attempt_id") or ""),
            request_digest=str(value.get("request_digest") or ""),
            recorded_at=_float(value.get("recorded_at"), time.time()),
            compensation=str(value.get("compensation") or ""),
            external_object_id=str(value.get("external_object_id") or ""),
            external_object_type=str(
                value.get("external_object_type") or ""),
            external_system=str(value.get("external_system") or ""),
            authoritative_query=_mapping(
                value.get("authoritative_query")),
            authoritative_result=_mapping(
                value.get("authoritative_result")),
            preflight=_mapping(value.get("preflight")),
            evidence=_mapping(value.get("evidence")),
            metadata=_mapping(value.get("metadata")),
        )


@dataclass(frozen=True)
class SideEffectIdentity:
    """Stable identity for one logical side-effecting invocation."""

    effect_id: str
    idempotency_key: str
    attempt_id: str
    request_digest: str

    @classmethod
    def derive(
        cls,
        *,
        task_id: str,
        turn_id: str,
        tool_name: str,
        tool_call_id: str,
        arguments: Mapping[str, object],
        logical_operation_id: str = "",
    ) -> "SideEffectIdentity":
        request_digest = hashlib.sha256(json.dumps(
            dict(arguments),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()
        operation_id = str(logical_operation_id or tool_call_id or "").strip()
        if not operation_id:
            raise ValueError(
                "SideEffectIdentity requires tool_call_id or "
                "logical_operation_id")
        seed = ":".join((
            str(task_id or ""),
            operation_id,
            str(tool_name or ""),
            request_digest,
        ))
        idempotency_key = "action-" + hashlib.sha256(
            seed.encode("utf-8")).hexdigest()
        effect_id = "effect-" + hashlib.sha256(
            idempotency_key.encode("utf-8")).hexdigest()[:16]
        attempt_id = "attempt-" + hashlib.sha256(
            f"{effect_id}:request".encode("utf-8")).hexdigest()[:16]
        return cls(
            effect_id=effect_id,
            idempotency_key=idempotency_key,
            attempt_id=attempt_id,
            request_digest=request_digest,
        )


@dataclass(frozen=True)
class SideEffectReplayDecision:
    """Whether task replay can proceed without duplicating external effects."""

    allowed: bool
    reason: str = ""
    blocking_effect_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(self, "reason", str(self.reason or ""))
        object.__setattr__(
            self,
            "blocking_effect_ids",
            _strings(self.blocking_effect_ids),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "blocking_effect_ids": list(self.blocking_effect_ids),
        }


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
            scope_valid = scope in {
                "*", effect.task_id, f"task:{effect.task_id}",
            }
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
