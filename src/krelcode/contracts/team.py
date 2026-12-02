"""Durable team manifests, work ownership, findings and A2A messages."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Sequence
from uuid import uuid4


def _mapping(value: object) -> Mapping[str, object]:
    return MappingProxyType(
        dict(value) if isinstance(value, Mapping) else {})


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


class TeamStatus(str, Enum):
    FORMING = "forming"
    ACTIVE = "active"
    WAITING = "waiting"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    FAILED = "failed"


class TeamTopology(str, Enum):
    SUPERVISOR_WORKER = "supervisor_worker"
    PEER = "peer"
    HIERARCHICAL = "hierarchical"


@dataclass(frozen=True)
class TopologySelectionContext:
    shared_write_workspace: bool = True
    all_read_only: bool = False
    independent_worktrees: bool = False
    stable_subteam_count: int = 0
    independent_acceptance_boundaries: int = 0
    arbitration_available: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "shared_write_workspace", "all_read_only",
            "independent_worktrees", "arbitration_available",
        ):
            object.__setattr__(
                self, name, bool(getattr(self, name)))
        object.__setattr__(
            self, "stable_subteam_count",
            max(0, int(self.stable_subteam_count)))
        object.__setattr__(
            self, "independent_acceptance_boundaries",
            max(0, int(self.independent_acceptance_boundaries)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    @classmethod
    def from_work_items(
        cls,
        work_items: Sequence[TeamWorkItem],
        *,
        stable_subteam_count: int = 0,
        independent_acceptance_boundaries: int = 0,
        arbitration_available: bool = False,
    ) -> "TopologySelectionContext":
        access = [
            str(item.metadata.get("workspace_access") or "")
            for item in work_items
        ]
        all_read_only = bool(access) and all(
            value in {"read", "read_only"} for value in access)
        independent = bool(work_items) and all(
            str(item.metadata.get("workspace_isolation") or "")
            in {"independent_worktree", "worktree"}
            for item in work_items
        )
        shared_write = any(
            value in {"write", "read_write"} for value in access
        ) and not independent
        return cls(
            shared_write_workspace=shared_write,
            all_read_only=all_read_only,
            independent_worktrees=independent,
            stable_subteam_count=stable_subteam_count,
            independent_acceptance_boundaries=(
                independent_acceptance_boundaries),
            arbitration_available=arbitration_available,
            metadata={
                "derived_from_work_items": [
                    item.work_item_id for item in work_items
                ],
            },
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "shared_write_workspace": self.shared_write_workspace,
            "all_read_only": self.all_read_only,
            "independent_worktrees": self.independent_worktrees,
            "stable_subteam_count": self.stable_subteam_count,
            "independent_acceptance_boundaries": (
                self.independent_acceptance_boundaries),
            "arbitration_available": self.arbitration_available,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TeamTopologyDecision:
    topology: TeamTopology | str
    reasons: tuple[str, ...]
    coordination_cost: str = "medium"
    context: TopologySelectionContext = field(
        default_factory=TopologySelectionContext)

    def __post_init__(self) -> None:
        object.__setattr__(self, "topology", TeamTopology(self.topology))
        object.__setattr__(self, "reasons", _strings(self.reasons))
        object.__setattr__(
            self,
            "coordination_cost",
            str(self.coordination_cost or "medium").strip(),
        )
        if not self.reasons:
            raise ValueError("TeamTopologyDecision 缺少选择理由")

    def to_dict(self) -> dict[str, object]:
        return {
            "topology": TeamTopology(self.topology).value,
            "reasons": list(self.reasons),
            "coordination_cost": self.coordination_cost,
            "context": self.context.to_dict(),
        }


class TeamMemberKind(str, Enum):
    LOCAL = "local"
    REMOTE = "remote"
    HUMAN = "human"


class TeamWorkItemStatus(str, Enum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in {
            TeamWorkItemStatus.COMPLETED,
            TeamWorkItemStatus.FAILED,
            TeamWorkItemStatus.ESCALATED,
            TeamWorkItemStatus.CANCELLED,
        }


class TeamFindingSeverity(str, Enum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class TeamFindingStatus(str, Enum):
    OPEN = "open"
    RESOLVED = "resolved"
    ACCEPTED = "accepted"
    ESCALATED = "escalated"


class TeamConflictStatus(str, Enum):
    OPEN = "open"
    RESOLVED = "resolved"
    ESCALATED = "escalated"


class TeamMessageKind(str, Enum):
    TASK_ASSIGNMENT = "task_assignment"
    STATUS = "status"
    HANDOFF = "handoff"
    FINDING = "finding"
    CONFLICT = "conflict"
    ESCALATION = "escalation"
    RESULT = "result"


class MemberAdapterOperation(str, Enum):
    SUBMIT = "submit"
    OBSERVE = "observe"
    STREAM = "stream"
    CANCEL = "cancel"
    RESUME = "resume"
    RETRY = "retry"
    REQUEST_INPUT = "request_input"
    UPLOAD_ARTIFACT = "upload_artifact"
    DOWNLOAD_ARTIFACT = "download_artifact"


class MemberAvailability(str, Enum):
    ONLINE = "online"
    STALE = "stale"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


class TeamArtifactStatus(str, Enum):
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"


class TeamReviewDecision(str, Enum):
    ACCEPTED = "accepted"
    CHANGES_REQUESTED = "changes_requested"
    REJECTED = "rejected"


class TeamMembershipStatus(str, Enum):
    ACTIVE = "active"
    LEFT = "left"


class TeamMessageVisibility(str, Enum):
    TEAM = "team"
    WORK_ITEM = "work_item"
    PARTICIPANTS = "participants"
    INTERFACE = "interface"


@dataclass(frozen=True)
class TeamMember:
    agent_id: str
    role: str
    definition: str = "general-purpose"
    capabilities: tuple[str, ...] = ()
    role_ids: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    permission_mode: str = ""
    mcp_servers: tuple[str, ...] = ()
    model: str = ""
    kind: TeamMemberKind | str = TeamMemberKind.LOCAL
    endpoint: str = ""
    protocol: str = "a2a"
    adapter_id: str = ""
    max_concurrency: int = 1
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "agent_id", "role", "definition", "permission_mode", "model",
            "endpoint", "protocol",
            "adapter_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.agent_id or not self.role:
            raise ValueError("TeamMember 缺少 agent_id/role")
        object.__setattr__(self, "kind", TeamMemberKind(self.kind))
        for name in ("capabilities", "allowed_tools", "mcp_servers"):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "role_ids", _strings(self.role_ids))
        object.__setattr__(
            self, "max_concurrency",
            max(1, int(self.max_concurrency)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def accepts(
        self,
        *,
        role: str,
        capabilities: Sequence[str],
    ) -> bool:
        required_role = str(role or "").strip()
        available = set(self.capabilities)
        roles = set(self.role_ids) | {self.role}
        return (
            self.kind is not TeamMemberKind.HUMAN
            and (not required_role or required_role in roles)
            and set(capabilities).issubset(available)
        )

    @property
    def all_role_ids(self) -> tuple[str, ...]:
        return _strings((self.role, *self.role_ids))

    def to_dict(self) -> dict[str, object]:
        return {
            "agent_id": self.agent_id,
            "role": self.role,
            "definition": self.definition,
            "capabilities": list(self.capabilities),
            "role_ids": list(self.role_ids),
            "allowed_tools": list(self.allowed_tools),
            "permission_mode": self.permission_mode,
            "mcp_servers": list(self.mcp_servers),
            "model": self.model,
            "kind": TeamMemberKind(self.kind).value,
            "endpoint": self.endpoint,
            "protocol": self.protocol,
            "adapter_id": self.adapter_id,
            "max_concurrency": self.max_concurrency,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamMember":
        return cls(
            agent_id=str(raw.get("agent_id") or ""),
            role=str(raw.get("role") or ""),
            definition=str(raw.get("definition") or "general-purpose"),
            capabilities=_strings(raw.get("capabilities")),
            role_ids=_strings(raw.get("role_ids")),
            allowed_tools=_strings(raw.get("allowed_tools")),
            permission_mode=str(raw.get("permission_mode") or ""),
            mcp_servers=_strings(raw.get("mcp_servers")),
            model=str(raw.get("model") or ""),
            kind=str(raw.get("kind") or "local"),
            endpoint=str(raw.get("endpoint") or ""),
            protocol=str(raw.get("protocol") or "a2a"),
            adapter_id=str(raw.get("adapter_id") or ""),
            max_concurrency=int(str(raw.get("max_concurrency") or 1)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamRoleDefinition:
    role_id: str
    responsibilities: tuple[str, ...] = ()
    deliverables: tuple[str, ...] = ()
    required_capabilities: tuple[str, ...] = ()
    decision_scope: tuple[str, ...] = ()
    escalation_triggers: tuple[str, ...] = ()
    can_execute: bool = True
    can_review: bool = False
    can_accept: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "role_id", str(self.role_id or "").strip())
        if not self.role_id:
            raise ValueError("TeamRoleDefinition.role_id 不能为空")
        for name in (
            "responsibilities", "deliverables", "required_capabilities",
            "decision_scope", "escalation_triggers",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        for name in ("can_execute", "can_review", "can_accept"):
            object.__setattr__(
                self, name, bool(getattr(self, name)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "role_id": self.role_id,
            "responsibilities": list(self.responsibilities),
            "deliverables": list(self.deliverables),
            "required_capabilities": list(self.required_capabilities),
            "decision_scope": list(self.decision_scope),
            "escalation_triggers": list(self.escalation_triggers),
            "can_execute": self.can_execute,
            "can_review": self.can_review,
            "can_accept": self.can_accept,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamRoleDefinition":
        return cls(
            role_id=str(raw.get("role_id") or ""),
            responsibilities=_strings(raw.get("responsibilities")),
            deliverables=_strings(raw.get("deliverables")),
            required_capabilities=_strings(
                raw.get("required_capabilities")),
            decision_scope=_strings(raw.get("decision_scope")),
            escalation_triggers=_strings(
                raw.get("escalation_triggers")),
            can_execute=bool(raw.get("can_execute", True)),
            can_review=bool(raw.get("can_review", False)),
            can_accept=bool(raw.get("can_accept", False)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamHandoff:
    handoff_id: str
    work_item_id: str
    from_member_id: str
    to_member_id: str
    reason: str = ""
    known_state: Mapping[str, object] = field(default_factory=dict)
    artifact_refs: tuple[str, ...] = ()
    recovery_checkpoint_id: str = ""
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "handoff_id",
            str(self.handoff_id or f"team-handoff-{uuid4().hex[:16]}"),
        )
        for name in (
            "work_item_id", "from_member_id", "to_member_id", "reason",
            "recovery_checkpoint_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.work_item_id or not self.to_member_id:
            raise ValueError("TeamHandoff 缺少 work_item/to_member")
        object.__setattr__(self, "known_state", _mapping(self.known_state))
        object.__setattr__(
            self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "handoff_id": self.handoff_id,
            "work_item_id": self.work_item_id,
            "from_member_id": self.from_member_id,
            "to_member_id": self.to_member_id,
            "reason": self.reason,
            "known_state": dict(self.known_state),
            "artifact_refs": list(self.artifact_refs),
            "recovery_checkpoint_id": self.recovery_checkpoint_id,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamHandoff":
        return cls(
            handoff_id=str(raw.get("handoff_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            from_member_id=str(raw.get("from_member_id") or ""),
            to_member_id=str(raw.get("to_member_id") or ""),
            reason=str(raw.get("reason") or ""),
            known_state=_mapping(raw.get("known_state")),
            artifact_refs=_strings(raw.get("artifact_refs")),
            recovery_checkpoint_id=str(
                raw.get("recovery_checkpoint_id") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


@dataclass(frozen=True)
class WorkItemAssignment:
    executor_member_ids: tuple[str, ...] = ()
    reviewer_member_ids: tuple[str, ...] = ()
    observer_member_ids: tuple[str, ...] = ()
    decision_owner: str = ""
    required_review_roles: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "executor_member_ids", "reviewer_member_ids",
            "observer_member_ids", "required_review_roles",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(
            self,
            "decision_owner",
            str(self.decision_owner or "").strip(),
        )
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    @property
    def participants(self) -> tuple[str, ...]:
        return _strings((
            *self.executor_member_ids,
            *self.reviewer_member_ids,
            *self.observer_member_ids,
            self.decision_owner,
        ))

    def to_dict(self) -> dict[str, object]:
        return {
            "executor_member_ids": list(self.executor_member_ids),
            "reviewer_member_ids": list(self.reviewer_member_ids),
            "observer_member_ids": list(self.observer_member_ids),
            "decision_owner": self.decision_owner,
            "required_review_roles": list(self.required_review_roles),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "WorkItemAssignment":
        return cls(
            executor_member_ids=_strings(
                raw.get("executor_member_ids")),
            reviewer_member_ids=_strings(
                raw.get("reviewer_member_ids")),
            observer_member_ids=_strings(
                raw.get("observer_member_ids")),
            decision_owner=str(raw.get("decision_owner") or ""),
            required_review_roles=_strings(
                raw.get("required_review_roles")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class WorkItemReview:
    review_id: str
    work_item_id: str
    reviewer_member_id: str
    role_id: str
    decision: TeamReviewDecision | str
    evidence_refs: tuple[str, ...] = ()
    statement: str = ""
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "review_id",
            str(self.review_id or f"work-review-{uuid4().hex[:16]}"),
        )
        for name in (
            "review_id", "work_item_id", "reviewer_member_id",
            "role_id", "statement",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.work_item_id or not self.reviewer_member_id:
            raise ValueError("WorkItemReview 缺少 work_item/reviewer")
        object.__setattr__(
            self, "decision", TeamReviewDecision(self.decision))
        object.__setattr__(
            self, "evidence_refs", _strings(self.evidence_refs))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "review_id": self.review_id,
            "work_item_id": self.work_item_id,
            "reviewer_member_id": self.reviewer_member_id,
            "role_id": self.role_id,
            "decision": TeamReviewDecision(self.decision).value,
            "evidence_refs": list(self.evidence_refs),
            "statement": self.statement,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "WorkItemReview":
        return cls(
            review_id=str(raw.get("review_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            reviewer_member_id=str(
                raw.get("reviewer_member_id") or ""),
            role_id=str(raw.get("role_id") or ""),
            decision=str(raw.get("decision") or "rejected"),
            evidence_refs=_strings(raw.get("evidence_refs")),
            statement=str(raw.get("statement") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamWorkItem:
    work_item_id: str
    objective: str
    role: str = ""
    required_capabilities: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    owner_member_id: str = ""
    assignment: WorkItemAssignment = field(
        default_factory=WorkItemAssignment)
    status: TeamWorkItemStatus | str = TeamWorkItemStatus.PENDING
    runtime_task_id: str = ""
    acceptance_criteria: tuple[str, ...] = ()
    required_evidence: tuple[str, ...] = ()
    attempts: int = 0
    artifact_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    result_ref: str = ""
    handoffs: tuple[TeamHandoff, ...] = ()
    reviews: tuple[WorkItemReview, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "work_item_id", "objective", "role", "owner_member_id",
            "runtime_task_id", "result_ref",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.work_item_id or not self.objective:
            raise ValueError("TeamWorkItem 缺少 work_item_id/objective")
        object.__setattr__(
            self,
            "required_capabilities",
            _strings(self.required_capabilities),
        )
        for name in (
            "depends_on", "acceptance_criteria", "required_evidence",
            "artifact_refs", "evidence_refs",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        if self.work_item_id in self.depends_on:
            raise ValueError("TeamWorkItem 不能依赖自己")
        assignment = self.assignment
        if not isinstance(assignment, WorkItemAssignment):
            assignment = WorkItemAssignment.from_dict(assignment)
        object.__setattr__(self, "assignment", assignment)
        if (
            not self.owner_member_id
            and assignment.executor_member_ids
        ):
            object.__setattr__(
                self, "owner_member_id", assignment.executor_member_ids[0])
        object.__setattr__(self, "status", TeamWorkItemStatus(self.status))
        object.__setattr__(
            self, "attempts", max(0, int(self.attempts)))
        object.__setattr__(
            self, "handoffs", tuple(self.handoffs or ()))
        object.__setattr__(
            self, "reviews", tuple(self.reviews or ()))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    def advance(
        self,
        *,
        status: TeamWorkItemStatus | str,
        owner_member_id: str | None = None,
        runtime_task_id: str | None = None,
        result_ref: str | None = None,
        artifact_refs: Sequence[str] | None = None,
        evidence_refs: Sequence[str] | None = None,
        handoff: TeamHandoff | None = None,
        assignment: WorkItemAssignment | None = None,
        review: WorkItemReview | None = None,
        increment_attempt: bool = False,
    ) -> "TeamWorkItem":
        return replace(
            self,
            status=TeamWorkItemStatus(status),
            owner_member_id=(
                self.owner_member_id
                if owner_member_id is None else owner_member_id),
            assignment=(
                self.assignment
                if assignment is None else assignment),
            runtime_task_id=(
                self.runtime_task_id
                if runtime_task_id is None else runtime_task_id),
            result_ref=(
                self.result_ref if result_ref is None else result_ref),
            artifact_refs=(
                self.artifact_refs
                if artifact_refs is None else _strings(artifact_refs)),
            evidence_refs=(
                self.evidence_refs
                if evidence_refs is None else _strings(evidence_refs)),
            handoffs=(
                self.handoffs + (handoff,) if handoff is not None
                else self.handoffs),
            reviews=(
                self.reviews + (review,) if review is not None
                else self.reviews),
            attempts=self.attempts + (1 if increment_attempt else 0),
            updated_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "work_item_id": self.work_item_id,
            "objective": self.objective,
            "role": self.role,
            "required_capabilities": list(self.required_capabilities),
            "depends_on": list(self.depends_on),
            "owner_member_id": self.owner_member_id,
            "assignment": self.assignment.to_dict(),
            "status": TeamWorkItemStatus(self.status).value,
            "runtime_task_id": self.runtime_task_id,
            "acceptance_criteria": list(self.acceptance_criteria),
            "required_evidence": list(self.required_evidence),
            "attempts": self.attempts,
            "artifact_refs": list(self.artifact_refs),
            "evidence_refs": list(self.evidence_refs),
            "result_ref": self.result_ref,
            "handoffs": [item.to_dict() for item in self.handoffs],
            "reviews": [item.to_dict() for item in self.reviews],
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamWorkItem":
        handoffs_raw = raw.get("handoffs")
        assignment_raw = raw.get("assignment")
        reviews_raw = raw.get("reviews")
        return cls(
            work_item_id=str(raw.get("work_item_id") or ""),
            objective=str(raw.get("objective") or ""),
            role=str(raw.get("role") or ""),
            required_capabilities=_strings(
                raw.get("required_capabilities")),
            depends_on=_strings(raw.get("depends_on")),
            owner_member_id=str(raw.get("owner_member_id") or ""),
            assignment=WorkItemAssignment.from_dict(
                assignment_raw
                if isinstance(assignment_raw, Mapping)
                else {}),
            status=str(raw.get("status") or "pending"),
            runtime_task_id=str(raw.get("runtime_task_id") or ""),
            acceptance_criteria=_strings(
                raw.get("acceptance_criteria")),
            required_evidence=_strings(raw.get("required_evidence")),
            attempts=int(str(raw.get("attempts") or 0)),
            artifact_refs=_strings(raw.get("artifact_refs")),
            evidence_refs=_strings(raw.get("evidence_refs")),
            result_ref=str(raw.get("result_ref") or ""),
            handoffs=tuple(
                TeamHandoff.from_dict(item)
                for item in (
                    handoffs_raw if isinstance(handoffs_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            reviews=tuple(
                WorkItemReview.from_dict(item)
                for item in (
                    reviews_raw if isinstance(reviews_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            metadata=_mapping(raw.get("metadata")),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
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


@dataclass(frozen=True)
class TeamMessage:
    message_id: str
    team_id: str
    sender_member_id: str
    recipient_member_id: str
    kind: TeamMessageKind | str
    payload: Mapping[str, object] = field(default_factory=dict)
    work_item_id: str = ""
    thread_id: str = ""
    visibility: TeamMessageVisibility | str = TeamMessageVisibility.TEAM
    visible_member_ids: tuple[str, ...] = ()
    interface_id: str = ""
    authority_effect: str = "none"
    deduplication_key: str = ""
    delivered_at: float = 0.0
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "message_id",
            str(self.message_id or f"team-message-{uuid4().hex[:18]}"),
        )
        for name in (
            "message_id", "team_id", "sender_member_id",
            "recipient_member_id", "work_item_id", "thread_id",
            "interface_id", "authority_effect", "deduplication_key",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "kind", TeamMessageKind(self.kind))
        object.__setattr__(
            self, "visibility", TeamMessageVisibility(self.visibility))
        if not self.team_id or not self.recipient_member_id:
            raise ValueError("TeamMessage 缺少 team/recipient")
        object.__setattr__(self, "payload", _mapping(self.payload))
        object.__setattr__(
            self, "visible_member_ids", _strings(self.visible_member_ids))
        object.__setattr__(
            self, "delivered_at", max(0.0, float(self.delivered_at)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def pending(self) -> bool:
        return self.delivered_at <= 0.0

    def mark_delivered(self) -> "TeamMessage":
        return replace(self, delivered_at=time.time())

    def to_dict(self) -> dict[str, object]:
        return {
            "message_id": self.message_id,
            "team_id": self.team_id,
            "sender_member_id": self.sender_member_id,
            "recipient_member_id": self.recipient_member_id,
            "kind": TeamMessageKind(self.kind).value,
            "payload": dict(self.payload),
            "work_item_id": self.work_item_id,
            "thread_id": self.thread_id,
            "visibility": TeamMessageVisibility(self.visibility).value,
            "visible_member_ids": list(self.visible_member_ids),
            "interface_id": self.interface_id,
            "authority_effect": self.authority_effect,
            "deduplication_key": self.deduplication_key,
            "delivered_at": self.delivered_at,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamMessage":
        return cls(
            message_id=str(raw.get("message_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            sender_member_id=str(raw.get("sender_member_id") or ""),
            recipient_member_id=str(raw.get("recipient_member_id") or ""),
            kind=str(raw.get("kind") or "status"),
            payload=_mapping(raw.get("payload")),
            work_item_id=str(raw.get("work_item_id") or ""),
            thread_id=str(raw.get("thread_id") or ""),
            visibility=str(raw.get("visibility") or "team"),
            visible_member_ids=_strings(raw.get("visible_member_ids")),
            interface_id=str(raw.get("interface_id") or ""),
            authority_effect=str(raw.get("authority_effect") or "none"),
            deduplication_key=str(raw.get("deduplication_key") or ""),
            delivered_at=float(str(raw.get("delivered_at") or 0.0)),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


@dataclass(frozen=True)
class MemberAdapterManifest:
    adapter_id: str
    protocol: str
    operations: tuple[MemberAdapterOperation | str, ...]
    workspace_modes: tuple[str, ...] = ()
    input_modes: tuple[str, ...] = ("text",)
    output_modes: tuple[str, ...] = ("text",)
    auth_schemes: tuple[str, ...] = ()
    supports_session_continuation: bool = False
    supports_remote_task_binding: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("adapter_id", "protocol"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.adapter_id or not self.protocol:
            raise ValueError("MemberAdapterManifest 缺少 adapter/protocol")
        object.__setattr__(
            self,
            "operations",
            tuple(MemberAdapterOperation(item) for item in self.operations),
        )
        for name in (
            "workspace_modes", "input_modes", "output_modes",
            "auth_schemes",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(
            self, "supports_session_continuation",
            bool(self.supports_session_continuation))
        object.__setattr__(
            self, "supports_remote_task_binding",
            bool(self.supports_remote_task_binding))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def supports(self, operation: MemberAdapterOperation | str) -> bool:
        return MemberAdapterOperation(operation) in self.operations

    def supports_workspace(self, mode: str) -> bool:
        return not mode or mode in self.workspace_modes

    def to_dict(self) -> dict[str, object]:
        return {
            "adapter_id": self.adapter_id,
            "protocol": self.protocol,
            "operations": [
                MemberAdapterOperation(item).value
                for item in self.operations
            ],
            "workspace_modes": list(self.workspace_modes),
            "input_modes": list(self.input_modes),
            "output_modes": list(self.output_modes),
            "auth_schemes": list(self.auth_schemes),
            "supports_session_continuation": (
                self.supports_session_continuation),
            "supports_remote_task_binding": (
                self.supports_remote_task_binding),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MemberAdapterManifest":
        operations = raw.get("operations")
        return cls(
            adapter_id=str(raw.get("adapter_id") or ""),
            protocol=str(raw.get("protocol") or ""),
            operations=tuple(
                str(item) for item in (
                    operations if isinstance(operations, list) else ())),
            workspace_modes=_strings(raw.get("workspace_modes")),
            input_modes=_strings(raw.get("input_modes")) or ("text",),
            output_modes=_strings(raw.get("output_modes")) or ("text",),
            auth_schemes=_strings(raw.get("auth_schemes")),
            supports_session_continuation=bool(
                raw.get("supports_session_continuation", False)),
            supports_remote_task_binding=bool(
                raw.get("supports_remote_task_binding", False)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class MemberAdapterProbe:
    probe_id: str
    adapter_id: str
    member_id: str
    observed_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    checks: Mapping[str, bool] = field(default_factory=dict)
    availability: MemberAvailability | str = MemberAvailability.ONLINE
    details: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "probe_id",
            str(self.probe_id or f"adapter-probe-{uuid4().hex[:16]}"),
        )
        for name in (
            "probe_id", "adapter_id", "member_id", "details",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.adapter_id or not self.member_id:
            raise ValueError("MemberAdapterProbe 缺少 adapter/member")
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self,
            "checks",
            MappingProxyType({
                str(key): bool(value)
                for key, value in self.checks.items()
            }),
        )
        object.__setattr__(
            self, "availability", MemberAvailability(self.availability))

    def healthy(self, *, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        return (
            MemberAvailability(self.availability)
            is MemberAvailability.ONLINE
            and (not self.expires_at or current < self.expires_at)
            and all(self.checks.values())
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "probe_id": self.probe_id,
            "adapter_id": self.adapter_id,
            "member_id": self.member_id,
            "observed_at": self.observed_at,
            "expires_at": self.expires_at,
            "checks": dict(self.checks),
            "availability": MemberAvailability(self.availability).value,
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MemberAdapterProbe":
        checks = raw.get("checks")
        return cls(
            probe_id=str(raw.get("probe_id") or ""),
            adapter_id=str(raw.get("adapter_id") or ""),
            member_id=str(raw.get("member_id") or ""),
            observed_at=float(str(raw.get("observed_at") or 0.0)),
            expires_at=float(str(raw.get("expires_at") or 0.0)),
            checks=(
                {str(key): bool(value) for key, value in checks.items()}
                if isinstance(checks, Mapping) else {}),
            availability=str(raw.get("availability") or "unknown"),
            details=str(raw.get("details") or ""),
        )


@dataclass(frozen=True)
class TeamMemberRuntimeBinding:
    binding_id: str
    team_id: str
    work_item_id: str
    member_id: str
    adapter_id: str
    local_task_id: str = ""
    remote_task_id: str = ""
    session_id: str = ""
    workspace_ref: str = ""
    environment_ref: str = ""
    event_cursor: int = 0
    last_seen_at: float = field(default_factory=time.time)
    availability: MemberAvailability | str = MemberAvailability.ONLINE
    artifact_refs: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "binding_id",
            str(self.binding_id or f"member-binding-{uuid4().hex[:16]}"),
        )
        for name in (
            "binding_id", "team_id", "work_item_id", "member_id",
            "adapter_id", "local_task_id", "remote_task_id", "session_id",
            "workspace_ref", "environment_ref",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.team_id, self.work_item_id, self.member_id,
            self.adapter_id,
        )):
            raise ValueError("TeamMemberRuntimeBinding 缺少身份")
        object.__setattr__(
            self, "event_cursor", max(0, int(self.event_cursor)))
        object.__setattr__(
            self, "last_seen_at", max(0.0, float(self.last_seen_at)))
        object.__setattr__(
            self, "availability", MemberAvailability(self.availability))
        object.__setattr__(
            self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def available(
        self,
        *,
        stale_after_seconds: float,
        now: float | None = None,
    ) -> bool:
        current = time.time() if now is None else float(now)
        return (
            self.availability is MemberAvailability.ONLINE
            and current - self.last_seen_at <= stale_after_seconds
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_id": self.binding_id,
            "team_id": self.team_id,
            "work_item_id": self.work_item_id,
            "member_id": self.member_id,
            "adapter_id": self.adapter_id,
            "local_task_id": self.local_task_id,
            "remote_task_id": self.remote_task_id,
            "session_id": self.session_id,
            "workspace_ref": self.workspace_ref,
            "environment_ref": self.environment_ref,
            "event_cursor": self.event_cursor,
            "last_seen_at": self.last_seen_at,
            "availability": MemberAvailability(self.availability).value,
            "artifact_refs": list(self.artifact_refs),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "TeamMemberRuntimeBinding":
        return cls(
            binding_id=str(raw.get("binding_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            member_id=str(raw.get("member_id") or ""),
            adapter_id=str(raw.get("adapter_id") or ""),
            local_task_id=str(raw.get("local_task_id") or ""),
            remote_task_id=str(raw.get("remote_task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            workspace_ref=str(raw.get("workspace_ref") or ""),
            environment_ref=str(raw.get("environment_ref") or ""),
            event_cursor=int(str(raw.get("event_cursor") or 0)),
            last_seen_at=float(str(raw.get("last_seen_at") or 0.0)),
            availability=str(raw.get("availability") or "unknown"),
            artifact_refs=_strings(raw.get("artifact_refs")),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamArtifactDelivery:
    delivery_id: str
    team_id: str
    work_item_id: str
    member_id: str
    artifact_id: str
    digest: str
    uri: str
    media_type: str = "application/octet-stream"
    name: str = ""
    size_bytes: int = 0
    status: TeamArtifactStatus | str = TeamArtifactStatus.READY
    source_scope: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "delivery_id",
            str(self.delivery_id or f"team-artifact-{uuid4().hex[:16]}"),
        )
        for name in (
            "delivery_id", "team_id", "work_item_id", "member_id",
            "artifact_id", "digest", "uri", "media_type", "name",
            "source_scope",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.team_id, self.work_item_id, self.member_id,
            self.artifact_id, self.digest,
        )):
            raise ValueError("TeamArtifactDelivery 缺少身份或 digest")
        object.__setattr__(
            self, "status", TeamArtifactStatus(self.status))
        object.__setattr__(
            self, "size_bytes", max(0, int(self.size_bytes)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "delivery_id": self.delivery_id,
            "team_id": self.team_id,
            "work_item_id": self.work_item_id,
            "member_id": self.member_id,
            "artifact_id": self.artifact_id,
            "digest": self.digest,
            "uri": self.uri,
            "media_type": self.media_type,
            "name": self.name,
            "size_bytes": self.size_bytes,
            "status": TeamArtifactStatus(self.status).value,
            "source_scope": self.source_scope,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamArtifactDelivery":
        return cls(
            delivery_id=str(raw.get("delivery_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            member_id=str(raw.get("member_id") or ""),
            artifact_id=str(raw.get("artifact_id") or ""),
            digest=str(raw.get("digest") or ""),
            uri=str(raw.get("uri") or ""),
            media_type=str(
                raw.get("media_type") or "application/octet-stream"),
            name=str(raw.get("name") or ""),
            size_bytes=int(str(raw.get("size_bytes") or 0)),
            status=str(raw.get("status") or "ready"),
            source_scope=str(raw.get("source_scope") or ""),
            metadata=_mapping(raw.get("metadata")),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamMembershipRevision:
    revision_id: str
    team_id: str
    member_id: str
    role_ids: tuple[str, ...]
    status: TeamMembershipStatus | str = TeamMembershipStatus.ACTIVE
    actor_id: str = ""
    reason: str = ""
    previous_revision_id: str = ""
    changed_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "revision_id",
            str(self.revision_id or f"membership-{uuid4().hex[:16]}"),
        )
        for name in (
            "revision_id", "team_id", "member_id", "actor_id", "reason",
            "previous_revision_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.team_id or not self.member_id:
            raise ValueError("TeamMembershipRevision 缺少 team/member")
        object.__setattr__(self, "role_ids", _strings(self.role_ids))
        object.__setattr__(
            self, "status", TeamMembershipStatus(self.status))
        object.__setattr__(
            self, "changed_at", max(0.0, float(self.changed_at)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "revision_id": self.revision_id,
            "team_id": self.team_id,
            "member_id": self.member_id,
            "role_ids": list(self.role_ids),
            "status": TeamMembershipStatus(self.status).value,
            "actor_id": self.actor_id,
            "reason": self.reason,
            "previous_revision_id": self.previous_revision_id,
            "changed_at": self.changed_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "TeamMembershipRevision":
        return cls(
            revision_id=str(raw.get("revision_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            member_id=str(raw.get("member_id") or ""),
            role_ids=_strings(raw.get("role_ids")),
            status=str(raw.get("status") or "active"),
            actor_id=str(raw.get("actor_id") or ""),
            reason=str(raw.get("reason") or ""),
            previous_revision_id=str(
                raw.get("previous_revision_id") or ""),
            changed_at=float(str(raw.get("changed_at") or 0.0)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamInterface:
    interface_id: str
    team_id: str
    name: str
    provider_member_ids: tuple[str, ...] = ()
    consumer_member_ids: tuple[str, ...] = ()
    work_item_ids: tuple[str, ...] = ()
    can_message: bool = True
    can_share_artifacts: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "interface_id",
            str(self.interface_id or f"team-interface-{uuid4().hex[:16]}"),
        )
        for name in ("interface_id", "team_id", "name"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.team_id or not self.name:
            raise ValueError("TeamInterface 缺少 team/name")
        for name in (
            "provider_member_ids", "consumer_member_ids", "work_item_ids",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "can_message", bool(self.can_message))
        object.__setattr__(
            self, "can_share_artifacts",
            bool(self.can_share_artifacts))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def includes(self, member_id: str) -> bool:
        return member_id in {
            *self.provider_member_ids, *self.consumer_member_ids}

    def to_dict(self) -> dict[str, object]:
        return {
            "interface_id": self.interface_id,
            "team_id": self.team_id,
            "name": self.name,
            "provider_member_ids": list(self.provider_member_ids),
            "consumer_member_ids": list(self.consumer_member_ids),
            "work_item_ids": list(self.work_item_ids),
            "can_message": self.can_message,
            "can_share_artifacts": self.can_share_artifacts,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamInterface":
        return cls(
            interface_id=str(raw.get("interface_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            name=str(raw.get("name") or ""),
            provider_member_ids=_strings(
                raw.get("provider_member_ids")),
            consumer_member_ids=_strings(
                raw.get("consumer_member_ids")),
            work_item_ids=_strings(raw.get("work_item_ids")),
            can_message=bool(raw.get("can_message", True)),
            can_share_artifacts=bool(
                raw.get("can_share_artifacts", True)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamManifest:
    team_id: str
    objective: str
    members: tuple[TeamMember, ...]
    roles: tuple[TeamRoleDefinition, ...] = ()
    topology: TeamTopology | str = TeamTopology.SUPERVISOR_WORKER
    owner_member_id: str = ""
    final_approver: str = ""
    arbitration_member_id: str = ""
    parent_team_id: str = ""
    subteam_ids: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    required_evidence: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    stop_conditions: tuple[str, ...] = ()
    version: int = 1
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "team_id", "objective", "owner_member_id", "final_approver",
            "arbitration_member_id", "parent_team_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.team_id or not self.objective:
            raise ValueError("TeamManifest 缺少 team_id/objective")
        members = tuple(self.members or ())
        if not members:
            raise ValueError("TeamManifest.members 不能为空")
        member_ids = tuple(item.agent_id for item in members)
        if len(member_ids) != len(set(member_ids)):
            raise ValueError("TeamManifest 成员 ID 必须唯一")
        object.__setattr__(self, "members", members)
        roles = tuple(self.roles or ())
        role_ids = tuple(item.role_id for item in roles)
        if len(role_ids) != len(set(role_ids)):
            raise ValueError("TeamManifest role_id 必须唯一")
        object.__setattr__(self, "roles", roles)
        object.__setattr__(self, "topology", TeamTopology(self.topology))
        object.__setattr__(self, "subteam_ids", _strings(self.subteam_ids))
        for name in (
            "acceptance_criteria", "required_evidence", "constraints",
            "stop_conditions",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "version", max(1, int(self.version)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        if self.owner_member_id and self.owner_member_id not in member_ids:
            raise ValueError("Team owner 不在成员列表中")
        if self.team_id in self.subteam_ids:
            raise ValueError("Team 不能把自己声明为子 Team")

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(include_digest=False),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    def member(self, member_id: str) -> TeamMember | None:
        return next((
            item for item in self.members
            if item.agent_id == member_id
        ), None)

    def role_definition(self, role_id: str) -> TeamRoleDefinition | None:
        return next((
            item for item in self.roles if item.role_id == role_id
        ), None)

    def eligible_members(
        self,
        *,
        role: str,
        capabilities: Sequence[str],
    ) -> tuple[TeamMember, ...]:
        return tuple(sorted(
            (
                item for item in self.members
                if item.accepts(
                    role=role, capabilities=capabilities)
            ),
            key=lambda item: item.agent_id,
        ))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "team_id": self.team_id,
            "objective": self.objective,
            "members": [item.to_dict() for item in self.members],
            "roles": [item.to_dict() for item in self.roles],
            "topology": TeamTopology(self.topology).value,
            "owner_member_id": self.owner_member_id,
            "final_approver": self.final_approver,
            "arbitration_member_id": self.arbitration_member_id,
            "parent_team_id": self.parent_team_id,
            "subteam_ids": list(self.subteam_ids),
            "acceptance_criteria": list(self.acceptance_criteria),
            "required_evidence": list(self.required_evidence),
            "constraints": list(self.constraints),
            "stop_conditions": list(self.stop_conditions),
            "version": self.version,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }
        if include_digest:
            payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamManifest":
        members_raw = raw.get("members")
        roles_raw = raw.get("roles")
        return cls(
            team_id=str(raw.get("team_id") or ""),
            objective=str(raw.get("objective") or ""),
            members=tuple(
                TeamMember.from_dict(item)
                for item in (
                    members_raw if isinstance(members_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            roles=tuple(
                TeamRoleDefinition.from_dict(item)
                for item in (
                    roles_raw if isinstance(roles_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            topology=str(raw.get("topology") or "supervisor_worker"),
            owner_member_id=str(raw.get("owner_member_id") or ""),
            final_approver=str(raw.get("final_approver") or ""),
            arbitration_member_id=str(
                raw.get("arbitration_member_id") or ""),
            parent_team_id=str(raw.get("parent_team_id") or ""),
            subteam_ids=_strings(raw.get("subteam_ids")),
            acceptance_criteria=_strings(
                raw.get("acceptance_criteria")),
            required_evidence=_strings(raw.get("required_evidence")),
            constraints=_strings(raw.get("constraints")),
            stop_conditions=_strings(raw.get("stop_conditions")),
            version=int(str(raw.get("version") or 1)),
            metadata=_mapping(raw.get("metadata")),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamState:
    manifest: TeamManifest
    work_items: tuple[TeamWorkItem, ...] = ()
    findings: tuple[TeamFinding, ...] = ()
    conflicts: tuple[TeamConflict, ...] = ()
    messages: tuple[TeamMessage, ...] = ()
    adapter_manifests: tuple[MemberAdapterManifest, ...] = ()
    adapter_probes: tuple[MemberAdapterProbe, ...] = ()
    runtime_bindings: tuple[TeamMemberRuntimeBinding, ...] = ()
    artifact_deliveries: tuple[TeamArtifactDelivery, ...] = ()
    membership_revisions: tuple[TeamMembershipRevision, ...] = ()
    interfaces: tuple[TeamInterface, ...] = ()
    status: TeamStatus | str = TeamStatus.ACTIVE
    accepted_by: str = ""
    accepted_at: float = 0.0
    acceptance_evidence: tuple[str, ...] = ()
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", TeamStatus(self.status))
        item_ids = tuple(item.work_item_id for item in self.work_items)
        if len(item_ids) != len(set(item_ids)):
            raise ValueError("TeamState WorkItem ID 必须唯一")
        for item in self.work_items:
            missing = set(item.depends_on) - set(item_ids)
            if missing:
                raise ValueError(
                    f"WorkItem {item.work_item_id} 依赖不存在: {missing}")
            if (
                not TeamWorkItemStatus(item.status).terminal
                and
                item.owner_member_id
                and self.manifest.member(item.owner_member_id) is None
            ):
                raise ValueError(
                    f"WorkItem owner 不在团队中: {item.owner_member_id}")
            if not TeamWorkItemStatus(item.status).terminal:
                unknown = set(item.assignment.participants) - {
                    member.agent_id for member in self.manifest.members}
                if unknown:
                    raise ValueError(
                        f"WorkItem participant 不在团队中: {unknown}")
        object.__setattr__(self, "accepted_by", str(
            self.accepted_by or "").strip())
        object.__setattr__(self, "accepted_at", max(
            0.0, float(self.accepted_at)))
        object.__setattr__(
            self,
            "acceptance_evidence",
            _strings(self.acceptance_evidence),
        )
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))
        object.__setattr__(
            self, "adapter_manifests", tuple(self.adapter_manifests))
        object.__setattr__(
            self, "adapter_probes", tuple(self.adapter_probes))
        object.__setattr__(
            self, "runtime_bindings", tuple(self.runtime_bindings))
        object.__setattr__(
            self, "artifact_deliveries", tuple(
                self.artifact_deliveries))
        object.__setattr__(
            self, "membership_revisions", tuple(
                self.membership_revisions))
        object.__setattr__(self, "interfaces", tuple(self.interfaces))

    def work_item(self, work_item_id: str) -> TeamWorkItem | None:
        return next((
            item for item in self.work_items
            if item.work_item_id == work_item_id
        ), None)

    def replace_work_item(self, item: TeamWorkItem) -> "TeamState":
        return replace(
            self,
            work_items=tuple(
                item if current.work_item_id == item.work_item_id else current
                for current in self.work_items
            ),
            updated_at=time.time(),
        )

    def add_finding(self, finding: TeamFinding) -> "TeamState":
        return replace(
            self,
            findings=(*self.findings, finding),
            updated_at=time.time(),
        )

    def add_conflict(self, conflict: TeamConflict) -> "TeamState":
        return replace(
            self,
            conflicts=(*self.conflicts, conflict),
            updated_at=time.time(),
        )

    def adapter_manifest(
        self,
        adapter_id: str,
    ) -> MemberAdapterManifest | None:
        return next((
            item for item in self.adapter_manifests
            if item.adapter_id == adapter_id
        ), None)

    def latest_probe(
        self,
        adapter_id: str,
        member_id: str,
    ) -> MemberAdapterProbe | None:
        matches = [
            item for item in self.adapter_probes
            if item.adapter_id == adapter_id
            and item.member_id == member_id
        ]
        return (
            max(matches, key=lambda item: item.observed_at)
            if matches else None
        )

    def runtime_binding(
        self,
        work_item_id: str,
    ) -> TeamMemberRuntimeBinding | None:
        return next((
            item for item in reversed(self.runtime_bindings)
            if item.work_item_id == work_item_id
        ), None)

    def interface(self, interface_id: str) -> TeamInterface | None:
        return next((
            item for item in self.interfaces
            if item.interface_id == interface_id
        ), None)

    def latest_membership(
        self,
        member_id: str,
    ) -> TeamMembershipRevision | None:
        matches = [
            item for item in self.membership_revisions
            if item.member_id == member_id
        ]
        return (
            max(matches, key=lambda item: item.changed_at)
            if matches else None
        )

    @property
    def open_conflicts(self) -> tuple[TeamConflict, ...]:
        return tuple(
            item for item in self.conflicts
            if item.status is TeamConflictStatus.OPEN
        )

    @property
    def blocking_findings(self) -> tuple[TeamFinding, ...]:
        return tuple(
            item for item in self.findings if item.blocks_completion)

    def to_dict(self) -> dict[str, object]:
        return {
            "manifest": self.manifest.to_dict(),
            "work_items": [item.to_dict() for item in self.work_items],
            "findings": [item.to_dict() for item in self.findings],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "messages": [item.to_dict() for item in self.messages],
            "adapter_manifests": [
                item.to_dict() for item in self.adapter_manifests
            ],
            "adapter_probes": [
                item.to_dict() for item in self.adapter_probes
            ],
            "runtime_bindings": [
                item.to_dict() for item in self.runtime_bindings
            ],
            "artifact_deliveries": [
                item.to_dict() for item in self.artifact_deliveries
            ],
            "membership_revisions": [
                item.to_dict() for item in self.membership_revisions
            ],
            "interfaces": [
                item.to_dict() for item in self.interfaces
            ],
            "status": TeamStatus(self.status).value,
            "accepted_by": self.accepted_by,
            "accepted_at": self.accepted_at,
            "acceptance_evidence": list(self.acceptance_evidence),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamState":
        manifest_raw = raw.get("manifest")
        if not isinstance(manifest_raw, Mapping):
            raise ValueError("TeamState.manifest 缺失")

        def records(name: str) -> list[Mapping[str, object]]:
            value = raw.get(name)
            return [
                item for item in value
                if isinstance(item, Mapping)
            ] if isinstance(value, list) else []

        return cls(
            manifest=TeamManifest.from_dict(manifest_raw),
            work_items=tuple(
                TeamWorkItem.from_dict(item)
                for item in records("work_items")),
            findings=tuple(
                TeamFinding.from_dict(item)
                for item in records("findings")),
            conflicts=tuple(
                TeamConflict.from_dict(item)
                for item in records("conflicts")),
            messages=tuple(
                TeamMessage.from_dict(item)
                for item in records("messages")),
            adapter_manifests=tuple(
                MemberAdapterManifest.from_dict(item)
                for item in records("adapter_manifests")),
            adapter_probes=tuple(
                MemberAdapterProbe.from_dict(item)
                for item in records("adapter_probes")),
            runtime_bindings=tuple(
                TeamMemberRuntimeBinding.from_dict(item)
                for item in records("runtime_bindings")),
            artifact_deliveries=tuple(
                TeamArtifactDelivery.from_dict(item)
                for item in records("artifact_deliveries")),
            membership_revisions=tuple(
                TeamMembershipRevision.from_dict(item)
                for item in records("membership_revisions")),
            interfaces=tuple(
                TeamInterface.from_dict(item)
                for item in records("interfaces")),
            status=str(raw.get("status") or "active"),
            accepted_by=str(raw.get("accepted_by") or ""),
            accepted_at=float(str(raw.get("accepted_at") or 0.0)),
            acceptance_evidence=_strings(
                raw.get("acceptance_evidence")),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamCompletionProjection:
    team_id: str
    can_complete: bool
    blockers: tuple[str, ...] = ()
    pending_work_item_ids: tuple[str, ...] = ()
    open_conflict_ids: tuple[str, ...] = ()
    blocking_finding_ids: tuple[str, ...] = ()
    requires_acceptance: bool = True
    accepted_by: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "team_id": self.team_id,
            "can_complete": self.can_complete,
            "blockers": list(self.blockers),
            "pending_work_item_ids": list(self.pending_work_item_ids),
            "open_conflict_ids": list(self.open_conflict_ids),
            "blocking_finding_ids": list(self.blocking_finding_ids),
            "requires_acceptance": self.requires_acceptance,
            "accepted_by": self.accepted_by,
        }


__all__ = [
    "MemberAdapterManifest",
    "MemberAdapterOperation",
    "MemberAdapterProbe",
    "MemberAvailability",
    "TeamInterface",
    "TeamArtifactDelivery",
    "TeamArtifactStatus",
    "TeamCompletionProjection",
    "TeamConflict",
    "TeamConflictStatus",
    "TeamFinding",
    "TeamFindingSeverity",
    "TeamFindingStatus",
    "TeamHandoff",
    "TeamManifest",
    "TeamMember",
    "TeamMemberKind",
    "TeamMemberRuntimeBinding",
    "TeamMembershipRevision",
    "TeamMembershipStatus",
    "TeamMessage",
    "TeamMessageKind",
    "TeamMessageVisibility",
    "TeamReviewDecision",
    "TeamRoleDefinition",
    "TeamState",
    "TeamStatus",
    "TeamTopology",
    "TeamTopologyDecision",
    "TeamWorkItem",
    "TeamWorkItemStatus",
    "TopologySelectionContext",
    "WorkItemAssignment",
    "WorkItemReview",
]
