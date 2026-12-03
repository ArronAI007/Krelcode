"""Team stop, revision, finding and conflict contracts."""
from __future__ import annotations
import time
from uuid import uuid4
from dataclasses import dataclass, field, replace
from typing import Mapping, Sequence

from .team_governance import (
    AuthorityBoundaryRef,
    AuthorityIntersection,
    TeamObservabilityPolicy,
    TeamTraceContext,
    WorkItemAuthoritySnapshot,
)
from .team_primitives import (
    _mapping,
    _strings,
)
from .team_enums import (
    TeamConflictStatus,
    TeamFindingSeverity,
    TeamFindingStatus,
    TeamRevisionKind,
    TeamStopAction,
)


@dataclass(frozen=True)
class TeamStopPolicy:
    max_wall_seconds: float = 0.0
    max_cost: float = 0.0
    max_work_items: int = 0
    max_total_runs: int = 0
    max_delegation_depth: int = 0
    max_retries_per_work_item: int = 0
    max_rework_rounds: int = 0
    max_no_progress_rounds: int = 0
    on_stop: TeamStopAction | str = TeamStopAction.NEEDS_USER

    def __post_init__(self) -> None:
        for name in (
            "max_work_items", "max_total_runs", "max_delegation_depth",
            "max_retries_per_work_item", "max_rework_rounds",
            "max_no_progress_rounds",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in ("max_wall_seconds", "max_cost"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(self, "on_stop", TeamStopAction(self.on_stop))

    def to_dict(self) -> dict[str, object]:
        return {
            "max_wall_seconds": self.max_wall_seconds,
            "max_cost": self.max_cost,
            "max_work_items": self.max_work_items,
            "max_total_runs": self.max_total_runs,
            "max_delegation_depth": self.max_delegation_depth,
            "max_retries_per_work_item": (
                self.max_retries_per_work_item),
            "max_rework_rounds": self.max_rework_rounds,
            "max_no_progress_rounds": self.max_no_progress_rounds,
            "on_stop": TeamStopAction(self.on_stop).value,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamStopPolicy":
        return cls(
            max_wall_seconds=float(str(
                raw.get("max_wall_seconds") or 0.0)),
            max_cost=float(str(raw.get("max_cost") or 0.0)),
            max_work_items=int(str(raw.get("max_work_items") or 0)),
            max_total_runs=int(str(raw.get("max_total_runs") or 0)),
            max_delegation_depth=int(str(
                raw.get("max_delegation_depth") or 0)),
            max_retries_per_work_item=int(str(
                raw.get("max_retries_per_work_item") or 0)),
            max_rework_rounds=int(str(
                raw.get("max_rework_rounds") or 0)),
            max_no_progress_rounds=int(str(
                raw.get("max_no_progress_rounds") or 0)),
            on_stop=str(raw.get("on_stop") or "needs_user"),
        )


@dataclass(frozen=True)
class TeamStopDecision:
    should_stop: bool
    reasons: tuple[str, ...] = ()
    action: TeamStopAction | str = TeamStopAction.NEEDS_USER

    def __post_init__(self) -> None:
        object.__setattr__(self, "reasons", _strings(self.reasons))
        object.__setattr__(self, "action", TeamStopAction(self.action))

    def to_dict(self) -> dict[str, object]:
        return {
            "should_stop": self.should_stop,
            "reasons": list(self.reasons),
            "action": TeamStopAction(self.action).value,
        }


@dataclass(frozen=True)
class TeamRevision:
    revision_id: str
    parent_revision_id: str
    kind: TeamRevisionKind | str
    summary: str
    affected_work_item_ids: tuple[str, ...] = ()
    preserved_work_item_ids: tuple[str, ...] = ()
    actor_member_id: str = ""
    digest: str = ""
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "revision_id", "parent_revision_id", "summary",
            "actor_member_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.revision_id or not self.summary:
            raise ValueError("TeamRevision 缺少 revision_id/summary")
        object.__setattr__(self, "kind", TeamRevisionKind(self.kind))
        object.__setattr__(
            self,
            "affected_work_item_ids",
            _strings(self.affected_work_item_ids),
        )
        object.__setattr__(
            self,
            "preserved_work_item_ids",
            _strings(self.preserved_work_item_ids),
        )
        object.__setattr__(
            self, "digest", str(self.digest or "").strip())
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "revision_id": self.revision_id,
            "parent_revision_id": self.parent_revision_id,
            "kind": TeamRevisionKind(self.kind).value,
            "summary": self.summary,
            "affected_work_item_ids": list(
                self.affected_work_item_ids),
            "preserved_work_item_ids": list(
                self.preserved_work_item_ids),
            "actor_member_id": self.actor_member_id,
            "digest": self.digest,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamRevision":
        return cls(
            revision_id=str(raw.get("revision_id") or ""),
            parent_revision_id=str(
                raw.get("parent_revision_id") or ""),
            kind=str(raw.get("kind") or "plan"),
            summary=str(raw.get("summary") or ""),
            affected_work_item_ids=_strings(
                raw.get("affected_work_item_ids")),
            preserved_work_item_ids=_strings(
                raw.get("preserved_work_item_ids")),
            actor_member_id=str(
                raw.get("actor_member_id") or ""),
            digest=str(raw.get("digest") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamFinding:
    finding_id: str
    work_item_id: str
    author_member_id: str
    severity: TeamFindingSeverity | str
    claim: str
    evidence_refs: tuple[str, ...] = ()
    status: TeamFindingStatus | str = TeamFindingStatus.OPEN
    blocking: bool = False
    resolution: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "finding_id",
            str(self.finding_id or f"finding-{uuid4().hex[:16]}"),
        )
        for name in (
            "finding_id", "work_item_id", "author_member_id", "claim",
            "resolution",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.work_item_id or not self.claim:
            raise ValueError("TeamFinding 缺少 work_item/claim")
        object.__setattr__(
            self, "severity", TeamFindingSeverity(self.severity))
        object.__setattr__(
            self, "status", TeamFindingStatus(self.status))
        object.__setattr__(
            self, "evidence_refs", _strings(self.evidence_refs))
        object.__setattr__(self, "blocking", bool(self.blocking))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    @property
    def blocks_completion(self) -> bool:
        return (
            self.status is TeamFindingStatus.OPEN
            and (
                self.blocking
                or self.severity in {
                    TeamFindingSeverity.HIGH,
                    TeamFindingSeverity.CRITICAL,
                }
            )
        )

    def resolve(self, resolution: str) -> "TeamFinding":
        return replace(
            self,
            status=TeamFindingStatus.RESOLVED,
            resolution=str(resolution),
            updated_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "finding_id": self.finding_id,
            "work_item_id": self.work_item_id,
            "author_member_id": self.author_member_id,
            "severity": TeamFindingSeverity(self.severity).value,
            "claim": self.claim,
            "evidence_refs": list(self.evidence_refs),
            "status": TeamFindingStatus(self.status).value,
            "blocking": self.blocking,
            "resolution": self.resolution,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamFinding":
        return cls(
            finding_id=str(raw.get("finding_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            author_member_id=str(raw.get("author_member_id") or ""),
            severity=str(raw.get("severity") or "medium"),
            claim=str(raw.get("claim") or ""),
            evidence_refs=_strings(raw.get("evidence_refs")),
            status=str(raw.get("status") or "open"),
            blocking=bool(raw.get("blocking", False)),
            resolution=str(raw.get("resolution") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamConflict:
    conflict_id: str
    statement: str
    work_item_ids: tuple[str, ...] = ()
    finding_ids: tuple[str, ...] = ()
    severity: TeamFindingSeverity | str = TeamFindingSeverity.HIGH
    status: TeamConflictStatus | str = TeamConflictStatus.OPEN
    owner_member_id: str = ""
    escalation_target: str = ""
    resolution: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "conflict_id",
            str(self.conflict_id or f"conflict-{uuid4().hex[:16]}"),
        )
        for name in (
            "conflict_id", "statement", "owner_member_id",
            "escalation_target", "resolution",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.statement:
            raise ValueError("TeamConflict.statement 不能为空")
        object.__setattr__(
            self, "work_item_ids", _strings(self.work_item_ids))
        object.__setattr__(
            self, "finding_ids", _strings(self.finding_ids))
        object.__setattr__(
            self, "severity", TeamFindingSeverity(self.severity))
        object.__setattr__(
            self, "status", TeamConflictStatus(self.status))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    def resolve(self, resolution: str) -> "TeamConflict":
        return replace(
            self,
            status=TeamConflictStatus.RESOLVED,
            resolution=str(resolution),
            updated_at=time.time(),
        )

    def escalate(self, target: str) -> "TeamConflict":
        return replace(
            self,
            status=TeamConflictStatus.ESCALATED,
            escalation_target=str(target),
            updated_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "conflict_id": self.conflict_id,
            "statement": self.statement,
            "work_item_ids": list(self.work_item_ids),
            "finding_ids": list(self.finding_ids),
            "severity": TeamFindingSeverity(self.severity).value,
            "status": TeamConflictStatus(self.status).value,
            "owner_member_id": self.owner_member_id,
            "escalation_target": self.escalation_target,
            "resolution": self.resolution,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamConflict":
        return cls(
            conflict_id=str(raw.get("conflict_id") or ""),
            statement=str(raw.get("statement") or ""),
            work_item_ids=_strings(raw.get("work_item_ids")),
            finding_ids=_strings(raw.get("finding_ids")),
            severity=str(raw.get("severity") or "high"),
            status=str(raw.get("status") or "open"),
            owner_member_id=str(raw.get("owner_member_id") or ""),
            escalation_target=str(raw.get("escalation_target") or ""),
            resolution=str(raw.get("resolution") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


__all__ = [
    "TeamConflict",
    "TeamFinding",
    "TeamRevision",
    "TeamStopDecision",
    "TeamStopPolicy",
]
