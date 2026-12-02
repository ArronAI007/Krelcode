"""Derived audit findings, investigation queries and runtime evidence."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence


class AuditFindingStatus(str, Enum):
    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    CLEARED = "cleared"
    UNKNOWN = "unknown"


class AuditSeverity(str, Enum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class AuditConfidence(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class AuditDispositionStatus(str, Enum):
    OPEN = "open"
    INVESTIGATING = "investigating"
    REMEDIATING = "remediating"
    REMEDIATED = "remediated"
    VERIFIED = "verified"
    CLOSED = "closed"


class RuntimeSideEffectKind(str, Enum):
    PROCESS_START = "process_start"
    PROCESS_EXIT = "process_exit"
    FILE_READ = "file_read"
    FILE_WRITE = "file_write"
    FILE_DELETE = "file_delete"
    NETWORK_CONNECT = "network_connect"


def _text(value: object) -> str:
    return str(value or "").strip()


def _nonnegative_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(str(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _nonnegative_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0


def _strings(value: object) -> tuple[str, ...]:
    values = value if isinstance(value, (list, tuple, set, frozenset)) else ()
    return tuple(dict.fromkeys(
        text for item in values if (text := _text(item))
    ))


@dataclass(frozen=True)
class AuditEntityRef:
    kind: str
    entity_id: str
    label: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", _text(self.kind))
        object.__setattr__(self, "entity_id", _text(self.entity_id))
        if not self.kind or not self.entity_id:
            raise ValueError("AuditEntityRef 需要 kind/entity_id")

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "entity_id": self.entity_id,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "AuditEntityRef":
        return cls(
            kind=str(raw.get("kind") or ""),
            entity_id=str(raw.get("entity_id") or ""),
            label=str(raw.get("label") or ""),
        )


@dataclass(frozen=True)
class AuditEvidenceRef:
    evidence_id: str
    source: str
    audit_sequence: int = 0
    audit_hash: str = ""
    trace_id: str = ""
    event_id: str = ""
    observed_at: float = 0.0
    digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "evidence_id", "source", "audit_hash", "trace_id",
            "event_id", "digest",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.evidence_id or not self.source:
            raise ValueError("AuditEvidenceRef 需要 evidence_id/source")
        object.__setattr__(
            self, "audit_sequence",
            _nonnegative_int(self.audit_sequence))
        object.__setattr__(
            self, "observed_at", _nonnegative_float(self.observed_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "evidence_id": self.evidence_id,
            "source": self.source,
            "audit_sequence": self.audit_sequence,
            "audit_hash": self.audit_hash,
            "trace_id": self.trace_id,
            "event_id": self.event_id,
            "observed_at": self.observed_at,
            "digest": self.digest,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "AuditEvidenceRef":
        metadata = raw.get("metadata")
        return cls(
            evidence_id=str(raw.get("evidence_id") or ""),
            source=str(raw.get("source") or ""),
            audit_sequence=_nonnegative_int(raw.get("audit_sequence")),
            audit_hash=str(raw.get("audit_hash") or ""),
            trace_id=str(raw.get("trace_id") or ""),
            event_id=str(raw.get("event_id") or ""),
            observed_at=_nonnegative_float(raw.get("observed_at")),
            digest=str(raw.get("digest") or ""),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class AuditFinding:
    finding_id: str
    rule_id: str
    rule_version: str
    title: str
    status: AuditFindingStatus | str
    severity: AuditSeverity | str
    confidence: AuditConfidence | str
    summary: str = ""
    entities: tuple[AuditEntityRef, ...] = ()
    evidence_refs: tuple[AuditEvidenceRef, ...] = ()
    first_seen_at: float = 0.0
    last_seen_at: float = 0.0
    revision: int = 1
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "finding_id", "rule_id", "rule_version", "title", "summary",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.finding_id or not self.rule_id or not self.rule_version:
            raise ValueError(
                "AuditFinding 需要 finding_id/rule_id/rule_version")
        object.__setattr__(
            self, "status", AuditFindingStatus(self.status))
        object.__setattr__(
            self, "severity", AuditSeverity(self.severity))
        object.__setattr__(
            self, "confidence", AuditConfidence(self.confidence))
        object.__setattr__(self, "entities", tuple(self.entities))
        object.__setattr__(
            self, "evidence_refs", tuple(self.evidence_refs))
        if not self.evidence_refs:
            raise ValueError("AuditFinding 至少需要一个证据引用")
        for name in (
            "first_seen_at", "last_seen_at", "created_at", "updated_at",
        ):
            object.__setattr__(
                self, name, _nonnegative_float(getattr(self, name)))
        object.__setattr__(
            self, "revision", max(1, _nonnegative_int(self.revision)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "finding_id": self.finding_id,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "title": self.title,
            "status": AuditFindingStatus(self.status).value,
            "severity": AuditSeverity(self.severity).value,
            "confidence": AuditConfidence(self.confidence).value,
            "summary": self.summary,
            "entities": [item.to_dict() for item in self.entities],
            "evidence_refs": [
                item.to_dict() for item in self.evidence_refs],
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "AuditFinding":
        entities = raw.get("entities")
        evidence = raw.get("evidence_refs")
        metadata = raw.get("metadata")
        return cls(
            finding_id=str(raw.get("finding_id") or ""),
            rule_id=str(raw.get("rule_id") or ""),
            rule_version=str(raw.get("rule_version") or ""),
            title=str(raw.get("title") or ""),
            status=str(raw.get("status") or "unknown"),
            severity=str(raw.get("severity") or "medium"),
            confidence=str(raw.get("confidence") or "low"),
            summary=str(raw.get("summary") or ""),
            entities=tuple(
                AuditEntityRef.from_dict(item)
                for item in (entities if isinstance(entities, list) else ())
                if isinstance(item, Mapping)
            ),
            evidence_refs=tuple(
                AuditEvidenceRef.from_dict(item)
                for item in (
                    evidence if isinstance(evidence, list) else ())
                if isinstance(item, Mapping)
            ),
            first_seen_at=_nonnegative_float(raw.get("first_seen_at")),
            last_seen_at=_nonnegative_float(raw.get("last_seen_at")),
            revision=_nonnegative_int(raw.get("revision")),
            created_at=_nonnegative_float(raw.get("created_at")),
            updated_at=_nonnegative_float(raw.get("updated_at")),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class AuditDisposition:
    disposition_id: str
    finding_id: str
    status: AuditDispositionStatus | str
    owner: str = ""
    reason: str = ""
    actions: tuple[Mapping[str, object], ...] = ()
    evidence_refs: tuple[AuditEvidenceRef, ...] = ()
    recorded_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "disposition_id", "finding_id", "owner", "reason",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.disposition_id or not self.finding_id:
            raise ValueError(
                "AuditDisposition 需要 disposition_id/finding_id")
        object.__setattr__(
            self, "status", AuditDispositionStatus(self.status))
        object.__setattr__(
            self,
            "actions",
            tuple(MappingProxyType(dict(item)) for item in self.actions
                  if isinstance(item, Mapping)),
        )
        object.__setattr__(
            self, "evidence_refs", tuple(self.evidence_refs))
        object.__setattr__(
            self, "recorded_at", _nonnegative_float(self.recorded_at))

    def to_dict(self) -> dict[str, object]:
        return {
            "disposition_id": self.disposition_id,
            "finding_id": self.finding_id,
            "status": AuditDispositionStatus(self.status).value,
            "owner": self.owner,
            "reason": self.reason,
            "actions": [dict(item) for item in self.actions],
            "evidence_refs": [
                item.to_dict() for item in self.evidence_refs],
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "AuditDisposition":
        actions = raw.get("actions")
        evidence = raw.get("evidence_refs")
        return cls(
            disposition_id=str(raw.get("disposition_id") or ""),
            finding_id=str(raw.get("finding_id") or ""),
            status=str(raw.get("status") or "open"),
            owner=str(raw.get("owner") or ""),
            reason=str(raw.get("reason") or ""),
            actions=tuple(
                item for item in (
                    actions if isinstance(actions, list) else ())
                if isinstance(item, Mapping)
            ),
            evidence_refs=tuple(
                AuditEvidenceRef.from_dict(item)
                for item in (
                    evidence if isinstance(evidence, list) else ())
                if isinstance(item, Mapping)
            ),
            recorded_at=_nonnegative_float(raw.get("recorded_at")),
        )


@dataclass(frozen=True)
class AuditFindingVerification:
    verification_id: str
    finding_id: str
    verified: bool | None = None
    verifier_id: str = ""
    summary: str = ""
    evidence_refs: tuple[AuditEvidenceRef, ...] = ()
    observed_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "verification_id", "finding_id", "verifier_id", "summary",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.verification_id or not self.finding_id:
            raise ValueError(
                "AuditFindingVerification 需要 verification_id/finding_id")
        object.__setattr__(
            self, "observed_at", _nonnegative_float(self.observed_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "verification_id": self.verification_id,
            "finding_id": self.finding_id,
            "verified": self.verified,
            "verifier_id": self.verifier_id,
            "summary": self.summary,
            "evidence_refs": [
                item.to_dict() for item in self.evidence_refs],
            "observed_at": self.observed_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "AuditFindingVerification":
        evidence = raw.get("evidence_refs")
        metadata = raw.get("metadata")
        verified = raw.get("verified")
        return cls(
            verification_id=str(raw.get("verification_id") or ""),
            finding_id=str(raw.get("finding_id") or ""),
            verified=(
                bool(verified)
                if isinstance(verified, bool) else None),
            verifier_id=str(raw.get("verifier_id") or ""),
            summary=str(raw.get("summary") or ""),
            evidence_refs=tuple(
                AuditEvidenceRef.from_dict(item)
                for item in (
                    evidence if isinstance(evidence, list) else ())
                if isinstance(item, Mapping)
            ),
            observed_at=_nonnegative_float(raw.get("observed_at")),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class AuditFindingView:
    finding: AuditFinding
    disposition: AuditDisposition | None = None
    verification: AuditFindingVerification | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "finding": self.finding.to_dict(),
            "disposition": (
                self.disposition.to_dict()
                if self.disposition is not None else None),
            "verification": (
                self.verification.to_dict()
                if self.verification is not None else None),
        }


@dataclass(frozen=True)
class AuditEntityQuery:
    tenant_id: str = ""
    principal_id: str = ""
    session_id: str = ""
    task_id: str = ""
    run_id: str = ""
    agent_id: str = ""
    delegation_id: str = ""
    tool_call_id: str = ""
    call_id: str = ""
    attempt_id: str = ""
    artifact_id: str = ""
    environment_id: str = ""
    verifier_id: str = ""
    context_manifest_id: str = ""
    event_type: str = ""
    started_at: float = 0.0
    ended_at: float = 0.0
    limit: int = 1_000

    def __post_init__(self) -> None:
        for name in (
            "tenant_id", "principal_id", "session_id", "task_id", "run_id",
            "agent_id", "delegation_id", "tool_call_id", "call_id",
            "attempt_id", "artifact_id", "environment_id", "verifier_id",
            "context_manifest_id", "event_type",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(
            self, "started_at", _nonnegative_float(self.started_at))
        object.__setattr__(
            self, "ended_at", _nonnegative_float(self.ended_at))
        object.__setattr__(
            self, "limit", max(1, min(_nonnegative_int(self.limit), 50_000)))

    def to_dict(self) -> dict[str, object]:
        return {
            name: str(getattr(self, name))
            for name in (
                "tenant_id", "principal_id", "session_id", "task_id",
                "run_id", "agent_id", "delegation_id", "tool_call_id",
                "call_id", "attempt_id", "artifact_id", "environment_id",
                "verifier_id", "context_manifest_id", "event_type",
            )
        } | {
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "limit": self.limit,
        }


@dataclass(frozen=True)
class AuditTimelineEntry:
    sequence: int
    record_type: str
    observed_at: float
    actor: str = ""
    summary: str = ""
    correlation: Mapping[str, str] = field(default_factory=dict)
    evidence: AuditEvidenceRef | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "sequence": self.sequence,
            "record_type": self.record_type,
            "observed_at": self.observed_at,
            "actor": self.actor,
            "summary": self.summary,
            "correlation": dict(self.correlation),
            "evidence": self.evidence.to_dict() if self.evidence else None,
        }


@dataclass(frozen=True)
class AuditTimeline:
    query: AuditEntityQuery
    entries: tuple[AuditTimelineEntry, ...] = ()
    chain_valid: bool = False
    total_matches: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "query": self.query.to_dict(),
            "entries": [item.to_dict() for item in self.entries],
            "chain_valid": self.chain_valid,
            "total_matches": self.total_matches,
        }


@dataclass(frozen=True)
class RuntimeSideEffectEvidence:
    evidence_id: str
    backend: str
    kind: RuntimeSideEffectKind | str
    task_id: str = ""
    run_id: str = ""
    agent_id: str = ""
    tool_call_id: str = ""
    environment_id: str = ""
    pid: int = 0
    parent_pid: int = 0
    path: str = ""
    target: str = ""
    action: str = ""
    occurred_at: float = 0.0
    observed_at: float = field(default_factory=time.time)
    digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "evidence_id", "backend", "task_id", "agent_id",
            "run_id", "tool_call_id", "environment_id", "path", "target",
            "action", "digest",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.evidence_id or not self.backend:
            raise ValueError(
                "RuntimeSideEffectEvidence 需要 evidence_id/backend")
        object.__setattr__(
            self, "kind", RuntimeSideEffectKind(self.kind))
        object.__setattr__(self, "pid", _nonnegative_int(self.pid))
        object.__setattr__(
            self, "parent_pid", _nonnegative_int(self.parent_pid))
        object.__setattr__(
            self, "occurred_at", _nonnegative_float(self.occurred_at))
        object.__setattr__(
            self, "observed_at", _nonnegative_float(self.observed_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "evidence_id": self.evidence_id,
            "backend": self.backend,
            "kind": RuntimeSideEffectKind(self.kind).value,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "agent_id": self.agent_id,
            "tool_call_id": self.tool_call_id,
            "environment_id": self.environment_id,
            "pid": self.pid,
            "parent_pid": self.parent_pid,
            "path": self.path,
            "target": self.target,
            "action": self.action,
            "occurred_at": self.occurred_at,
            "observed_at": self.observed_at,
            "digest": self.digest,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "RuntimeSideEffectEvidence":
        metadata = raw.get("metadata")
        return cls(
            evidence_id=str(raw.get("evidence_id") or ""),
            backend=str(raw.get("backend") or ""),
            kind=str(raw.get("kind") or ""),
            task_id=str(raw.get("task_id") or ""),
            run_id=str(raw.get("run_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            tool_call_id=str(raw.get("tool_call_id") or ""),
            environment_id=str(raw.get("environment_id") or ""),
            pid=_nonnegative_int(raw.get("pid")),
            parent_pid=_nonnegative_int(raw.get("parent_pid")),
            path=str(raw.get("path") or ""),
            target=str(raw.get("target") or ""),
            action=str(raw.get("action") or ""),
            occurred_at=_nonnegative_float(raw.get("occurred_at")),
            observed_at=_nonnegative_float(raw.get("observed_at")),
            digest=str(raw.get("digest") or ""),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


class RuntimeSideEffectEvidenceSink(Protocol):
    def record(self, evidence: RuntimeSideEffectEvidence) -> None: ...


def stable_audit_finding_id(
    *,
    rule_id: str,
    rule_version: str,
    entities: Sequence[AuditEntityRef],
    scope_key: str,
) -> str:
    payload = {
        "rule_id": _text(rule_id),
        "rule_version": _text(rule_version),
        "scope_key": _text(scope_key),
        "entities": sorted(
            f"{item.kind}:{item.entity_id}" for item in entities),
    }
    digest = hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return f"audit-finding-{digest[:20]}"


def new_audit_disposition_id() -> str:
    return f"audit-disposition-{uuid.uuid4().hex[:16]}"


def new_audit_verification_id() -> str:
    return f"audit-verification-{uuid.uuid4().hex[:16]}"


__all__ = [
    "AuditConfidence",
    "AuditDisposition",
    "AuditDispositionStatus",
    "AuditEntityQuery",
    "AuditEntityRef",
    "AuditEvidenceRef",
    "AuditFinding",
    "AuditFindingStatus",
    "AuditFindingVerification",
    "AuditFindingView",
    "AuditSeverity",
    "AuditTimeline",
    "AuditTimelineEntry",
    "RuntimeSideEffectEvidence",
    "RuntimeSideEffectEvidenceSink",
    "RuntimeSideEffectKind",
    "new_audit_disposition_id",
    "new_audit_verification_id",
    "stable_audit_finding_id",
]
