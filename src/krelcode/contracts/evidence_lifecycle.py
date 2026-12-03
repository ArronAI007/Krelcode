"""Candidate, selected and accepted evidence lifecycle contracts."""

from __future__ import annotations

from typing import Optional

from .acceptance import AcceptanceResult

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


class EvidenceLifecycleStatus(str, Enum):
    CANDIDATE = "candidate"
    SELECTED = "selected"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    STALE = "stale"


@dataclass(frozen=True)
class EvidenceLifecycleRecord:
    evidence_id: str
    task_id: str
    kind: str
    source: str
    digest: str
    status: EvidenceLifecycleStatus | str = (
        EvidenceLifecycleStatus.CANDIDATE)
    scope: tuple[str, ...] = ()
    observed_at: float = field(default_factory=time.time)
    selected_by_checks: tuple[str, ...] = ()
    rejected_reason: str = ""
    superseded_by: str = ""
    retention_rule_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "evidence_id", "task_id", "kind", "source", "digest",
            "rejected_reason", "superseded_by", "retention_rule_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.evidence_id, self.task_id, self.kind, self.source,
        )):
            raise ValueError("EvidenceLifecycleRecord 缺少必要字段")
        object.__setattr__(
            self, "status", EvidenceLifecycleStatus(self.status))
        for name in ("scope", "selected_by_checks"):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "evidence_id": self.evidence_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "source": self.source,
            "digest": self.digest,
            "status": EvidenceLifecycleStatus(self.status).value,
            "scope": list(self.scope),
            "observed_at": self.observed_at,
            "selected_by_checks": list(self.selected_by_checks),
            "rejected_reason": self.rejected_reason,
            "superseded_by": self.superseded_by,
            "retention_rule_id": self.retention_rule_id,
            "metadata": dict(self.metadata),
        }


class EvidenceLifecycleError(RuntimeError):
    """An evidence transition is invalid or refers to missing state."""


class EvidenceLifecycleStorePort(Protocol):
    def add_candidate(
        self,
        record: EvidenceLifecycleRecord,
    ) -> EvidenceLifecycleRecord: ...

    def select(
        self,
        evidence_id: str,
        check_id: str,
    ) -> EvidenceLifecycleRecord: ...

    def accept(
        self,
        evidence_id: str,
        check_id: str = "",
    ) -> EvidenceLifecycleRecord: ...

    def reject(
        self,
        evidence_id: str,
        reason: str,
    ) -> EvidenceLifecycleRecord: ...

    def mark_stale(
        self,
        evidence_id: str,
        *,
        superseded_by: str = "",
    ) -> EvidenceLifecycleRecord: ...

    def get(self, evidence_id: str) -> EvidenceLifecycleRecord | None: ...

    def list_for_task(
        self,
        task_id: str,
        *,
        statuses: tuple[EvidenceLifecycleStatus | str, ...] = (),
    ) -> tuple[EvidenceLifecycleRecord, ...]: ...


class AcceptanceEvidenceProjectionPort(Protocol):
    """Project one acceptance result into evidence lifecycle transitions.

    The projection is governance policy, not harness mechanics: the harness only
    knows that an acceptance result can be projected into the store it already
    owns.  Composition supplies the implementation.
    """

    def __call__(
        self,
        store: EvidenceLifecycleStorePort,
        *,
        task_id: str,
        result: AcceptanceResult,
    ) -> tuple[EvidenceLifecycleRecord, ...]: ...


__all__ = [
    "AcceptanceEvidenceProjectionPort",
    "EvidenceLifecycleError",
    "EvidenceLifecycleRecord",
    "EvidenceLifecycleStatus",
    "EvidenceLifecycleStorePort",
]
