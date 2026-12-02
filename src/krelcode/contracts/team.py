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

from .communication import (
    CommunicationContract,
    CommunicationNegotiation,
    TransportBackpressure,
    TransportDisposition,
)
from .delegation_primitives import DelegationKnownContext
from .team_governance import (
    AuthorityBoundaryRef,
    AuthorityIntersection,
    TeamObservabilityPolicy,
    TeamTraceContext,
    WorkItemAuthoritySnapshot,
)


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
    READY_FOR_ACCEPTANCE = "ready_for_acceptance"
    ACCEPTED = "accepted"
    REJECTED_FOR_REVISION = "rejected_for_revision"
    ARCHIVED = "archived"
    NEEDS_USER = "needs_user"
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


class WorkItemRunReason(str, Enum):
    INITIAL = "initial"
    RETRY = "retry"
    RECOVERY = "recovery"
    REASSIGNMENT = "reassignment"
    REWORK = "rework"
    PLAN_CHANGE = "plan_change"
    REQUIREMENT_CHANGE = "requirement_change"


class WorkItemRunStatus(str, Enum):
    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


class WorkItemBlockerKind(str, Enum):
    DEPENDENCY = "dependency"
    TOOL = "tool"
    ENVIRONMENT = "environment"
    APPROVAL = "approval"
    ARTIFACT = "artifact"
    EXTERNAL = "external"
    OTHER = "other"


class WorkItemBlockerStatus(str, Enum):
    OPEN = "open"
    RESOLVED = "resolved"
    ESCALATED = "escalated"


class TeamStopAction(str, Enum):
    BLOCKED = "blocked"
    FAILED = "failed"
    NEEDS_USER = "needs_user"


class TeamRevisionKind(str, Enum):
    PLAN = "plan"
    REQUIREMENT = "requirement"


class TeamMembershipStatus(str, Enum):
    ACTIVE = "active"
    LEFT = "left"


class TeamMessageVisibility(str, Enum):
    TEAM = "team"
    WORK_ITEM = "work_item"
    PARTICIPANTS = "participants"
    INTERFACE = "interface"


class TeamMessageDeliveryStatus(str, Enum):
    PENDING = "pending"
    DELIVERING = "delivering"
    DELIVERED = "delivered"
    RETRY_WAIT = "retry_wait"
    DEAD_LETTER = "dead_letter"


@dataclass(frozen=True)
class TeamMessageTransportReceipt:
    receipt_id: str = ""
    disposition: TransportDisposition | str = TransportDisposition.DELIVERED
    backpressure: TransportBackpressure = field(
        default_factory=TransportBackpressure)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "receipt_id", str(self.receipt_id or "").strip())
        object.__setattr__(
            self, "disposition", TransportDisposition(self.disposition))
        backpressure = self.backpressure
        if isinstance(backpressure, Mapping):
            backpressure = TransportBackpressure.from_dict(backpressure)
        if not isinstance(backpressure, TransportBackpressure):
            raise TypeError(
                "TeamMessageTransportReceipt.backpressure 类型无效")
        object.__setattr__(self, "backpressure", backpressure)
        object.__setattr__(
            self, "metadata", _mapping(self.metadata))

    @property
    def accepted(self) -> bool:
        return self.disposition in {
            TransportDisposition.ACCEPTED,
            TransportDisposition.DELIVERED,
            TransportDisposition.DUPLICATE,
        }

    @property
    def delivered(self) -> bool:
        return self.disposition in {
            TransportDisposition.DELIVERED,
            TransportDisposition.DUPLICATE,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "receipt_id": self.receipt_id,
            "disposition": TransportDisposition(self.disposition).value,
            "backpressure": self.backpressure.to_dict(),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "TeamMessageTransportReceipt":
        return cls(
            receipt_id=str(raw.get("receipt_id") or ""),
            disposition=str(raw.get("disposition") or "unknown"),
            backpressure=TransportBackpressure.from_dict(
                _mapping(raw.get("backpressure"))),
            metadata=_mapping(raw.get("metadata")),
        )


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
    known_context: DelegationKnownContext = field(
        default_factory=DelegationKnownContext)
    artifact_refs: tuple[str, ...] = ()
    input_bindings: tuple[WorkItemInputArtifactBinding, ...] = ()
    output_bindings: tuple[WorkItemOutputArtifactBinding, ...] = ()
    blocker_ids: tuple[str, ...] = ()
    review_ids: tuple[str, ...] = ()
    source_run_id: str = ""
    plan_revision_id: str = ""
    requirement_revision_id: str = ""
    requirement_digest: str = ""
    recovery_checkpoint_id: str = ""
    authority_boundary: AuthorityBoundaryRef | None = None
    authority_intersection: AuthorityIntersection | None = None
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "handoff_id",
            str(self.handoff_id or f"team-handoff-{uuid4().hex[:16]}"),
        )
        for name in (
            "work_item_id", "from_member_id", "to_member_id", "reason",
            "source_run_id", "plan_revision_id",
            "requirement_revision_id", "requirement_digest",
            "recovery_checkpoint_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.work_item_id or not self.to_member_id:
            raise ValueError("TeamHandoff 缺少 work_item/to_member")
        object.__setattr__(self, "known_state", _mapping(self.known_state))
        known_context = self.known_context
        if not isinstance(known_context, DelegationKnownContext):
            known_context = DelegationKnownContext.from_mapping(
                known_context
                if isinstance(known_context, Mapping) else None)
        object.__setattr__(self, "known_context", known_context)
        object.__setattr__(
            self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(
            self, "input_bindings", tuple(self.input_bindings))
        object.__setattr__(
            self, "output_bindings", tuple(self.output_bindings))
        object.__setattr__(
            self, "blocker_ids", _strings(self.blocker_ids))
        object.__setattr__(
            self, "review_ids", _strings(self.review_ids))
        boundary = self.authority_boundary
        if isinstance(boundary, Mapping):
            boundary = AuthorityBoundaryRef.from_dict(boundary)
        if boundary is not None and not isinstance(
            boundary, AuthorityBoundaryRef
        ):
            raise TypeError("TeamHandoff.authority_boundary 类型无效")
        object.__setattr__(self, "authority_boundary", boundary)
        intersection = self.authority_intersection
        if isinstance(intersection, Mapping):
            intersection = AuthorityIntersection.from_dict(intersection)
        if intersection is not None and not isinstance(
            intersection, AuthorityIntersection
        ):
            raise TypeError(
                "TeamHandoff.authority_intersection 类型无效")
        object.__setattr__(
            self, "authority_intersection", intersection)
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, object]:
        return {
            "handoff_id": self.handoff_id,
            "work_item_id": self.work_item_id,
            "from_member_id": self.from_member_id,
            "to_member_id": self.to_member_id,
            "reason": self.reason,
            "known_state": dict(self.known_state),
            "known_context": self.known_context.to_dict(),
            "artifact_refs": list(self.artifact_refs),
            "input_bindings": [
                item.to_dict() for item in self.input_bindings
            ],
            "output_bindings": [
                item.to_dict() for item in self.output_bindings
            ],
            "blocker_ids": list(self.blocker_ids),
            "review_ids": list(self.review_ids),
            "source_run_id": self.source_run_id,
            "plan_revision_id": self.plan_revision_id,
            "requirement_revision_id": self.requirement_revision_id,
            "requirement_digest": self.requirement_digest,
            "recovery_checkpoint_id": self.recovery_checkpoint_id,
            "authority_boundary": (
                self.authority_boundary.to_dict()
                if self.authority_boundary is not None else None),
            "authority_intersection": (
                self.authority_intersection.to_dict()
                if self.authority_intersection is not None else None),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamHandoff":
        inputs = raw.get("input_bindings")
        outputs = raw.get("output_bindings")
        known_context_raw = raw.get("known_context")
        known_context = (
            known_context_raw
            if isinstance(known_context_raw, Mapping) else None)
        boundary_raw = raw.get("authority_boundary")
        intersection_raw = raw.get("authority_intersection")
        return cls(
            handoff_id=str(raw.get("handoff_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            from_member_id=str(raw.get("from_member_id") or ""),
            to_member_id=str(raw.get("to_member_id") or ""),
            reason=str(raw.get("reason") or ""),
            known_state=_mapping(raw.get("known_state")),
            known_context=DelegationKnownContext.from_mapping(
                known_context),
            artifact_refs=_strings(raw.get("artifact_refs")),
            input_bindings=tuple(
                WorkItemInputArtifactBinding.from_dict(item)
                for item in (
                    inputs if isinstance(inputs, list) else ())
                if isinstance(item, Mapping)
            ),
            output_bindings=tuple(
                WorkItemOutputArtifactBinding.from_dict(item)
                for item in (
                    outputs if isinstance(outputs, list) else ())
                if isinstance(item, Mapping)
            ),
            blocker_ids=_strings(raw.get("blocker_ids")),
            review_ids=_strings(raw.get("review_ids")),
            source_run_id=str(raw.get("source_run_id") or ""),
            plan_revision_id=str(raw.get("plan_revision_id") or ""),
            requirement_revision_id=str(
                raw.get("requirement_revision_id") or ""),
            requirement_digest=str(
                raw.get("requirement_digest") or ""),
            recovery_checkpoint_id=str(
                raw.get("recovery_checkpoint_id") or ""),
            authority_boundary=(
                AuthorityBoundaryRef.from_dict(boundary_raw)
                if isinstance(boundary_raw, Mapping) else None),
            authority_intersection=(
                AuthorityIntersection.from_dict(intersection_raw)
                if isinstance(intersection_raw, Mapping) else None),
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
class WorkItemInputArtifactBinding:
    binding_id: str
    name: str
    artifact_id: str
    digest: str
    version_group_id: str = ""
    required: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "binding_id",
            str(self.binding_id or f"input-binding-{uuid4().hex[:16]}"),
        )
        for name in (
            "binding_id", "name", "artifact_id", "digest",
            "version_group_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.artifact_id or not self.digest:
            raise ValueError("InputArtifactBinding 缺少 artifact/digest")
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_id": self.binding_id,
            "name": self.name,
            "artifact_id": self.artifact_id,
            "digest": self.digest,
            "version_group_id": self.version_group_id,
            "required": self.required,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "WorkItemInputArtifactBinding":
        return cls(
            binding_id=str(raw.get("binding_id") or ""),
            name=str(raw.get("name") or ""),
            artifact_id=str(raw.get("artifact_id") or ""),
            digest=str(raw.get("digest") or ""),
            version_group_id=str(raw.get("version_group_id") or ""),
            required=bool(raw.get("required", True)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class WorkItemOutputArtifactBinding:
    binding_id: str
    role: str
    artifact_id: str
    digest: str
    version_group_id: str = ""
    supersedes_artifact_id: str = ""
    current: bool = True
    run_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "binding_id",
            str(self.binding_id or f"output-binding-{uuid4().hex[:16]}"),
        )
        for name in (
            "binding_id", "role", "artifact_id", "digest",
            "version_group_id", "supersedes_artifact_id", "run_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.role or not self.artifact_id or not self.digest:
            raise ValueError(
                "OutputArtifactBinding 缺少 role/artifact/digest")
        object.__setattr__(self, "current", bool(self.current))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_id": self.binding_id,
            "role": self.role,
            "artifact_id": self.artifact_id,
            "digest": self.digest,
            "version_group_id": self.version_group_id,
            "supersedes_artifact_id": self.supersedes_artifact_id,
            "current": self.current,
            "run_id": self.run_id,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "WorkItemOutputArtifactBinding":
        return cls(
            binding_id=str(raw.get("binding_id") or ""),
            role=str(raw.get("role") or ""),
            artifact_id=str(raw.get("artifact_id") or ""),
            digest=str(raw.get("digest") or ""),
            version_group_id=str(raw.get("version_group_id") or ""),
            supersedes_artifact_id=str(
                raw.get("supersedes_artifact_id") or ""),
            current=bool(raw.get("current", True)),
            run_id=str(raw.get("run_id") or ""),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class WorkItemRun:
    run_id: str
    work_item_id: str
    run_number: int
    reason: WorkItemRunReason | str
    status: WorkItemRunStatus | str
    reason_detail: str = ""
    executor_member_id: str = ""
    runtime_task_id: str = ""
    session_id: str = ""
    workspace_ref: str = ""
    environment_ref: str = ""
    input_bindings: tuple[WorkItemInputArtifactBinding, ...] = ()
    output_bindings: tuple[WorkItemOutputArtifactBinding, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    blocker_ids: tuple[str, ...] = ()
    cost_usd: float = 0.0
    usage_known: bool = True
    outcome: str = ""
    plan_revision_id: str = ""
    requirement_revision_id: str = ""
    requirement_digest: str = ""
    authority_snapshot: WorkItemAuthoritySnapshot | None = None
    trace_context: TeamTraceContext | None = None
    started_at: float = field(default_factory=time.time)
    ended_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "run_id",
            str(self.run_id or f"work-run-{uuid4().hex[:18]}"),
        )
        object.__setattr__(
            self,
            "work_item_id",
            str(self.work_item_id or "").strip(),
        )
        if not self.work_item_id:
            raise ValueError("WorkItemRun.work_item_id 不能为空")
        object.__setattr__(
            self, "run_number", max(1, int(self.run_number)))
        object.__setattr__(
            self, "reason", WorkItemRunReason(self.reason))
        object.__setattr__(
            self, "status", WorkItemRunStatus(self.status))
        for name in (
            "executor_member_id", "runtime_task_id", "session_id",
            "workspace_ref", "environment_ref", "outcome",
            "reason_detail",
            "plan_revision_id", "requirement_revision_id",
            "requirement_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "input_bindings", tuple(self.input_bindings))
        object.__setattr__(
            self, "output_bindings", tuple(self.output_bindings))
        object.__setattr__(
            self, "evidence_refs", _strings(self.evidence_refs))
        object.__setattr__(
            self, "blocker_ids", _strings(self.blocker_ids))
        object.__setattr__(
            self, "cost_usd", max(0.0, float(self.cost_usd)))
        object.__setattr__(self, "usage_known", bool(self.usage_known))
        object.__setattr__(
            self, "started_at", max(0.0, float(self.started_at)))
        object.__setattr__(
            self, "ended_at", max(0.0, float(self.ended_at)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        authority = self.authority_snapshot
        if isinstance(authority, Mapping):
            authority = WorkItemAuthoritySnapshot.from_dict(authority)
        if authority is not None and not isinstance(
            authority, WorkItemAuthoritySnapshot
        ):
            raise TypeError(
                "WorkItemRun.authority_snapshot 类型无效")
        object.__setattr__(self, "authority_snapshot", authority)
        trace = self.trace_context
        if isinstance(trace, Mapping):
            trace = TeamTraceContext.from_dict(trace)
        if trace is not None and not isinstance(trace, TeamTraceContext):
            raise TypeError("WorkItemRun.trace_context 类型无效")
        object.__setattr__(self, "trace_context", trace)

    def finish(
        self,
        *,
        status: WorkItemRunStatus | str,
        outcome: str,
        outputs: Sequence[WorkItemOutputArtifactBinding] = (),
        evidence_refs: Sequence[str] = (),
        blocker_ids: Sequence[str] = (),
    ) -> "WorkItemRun":
        return replace(
            self,
            status=WorkItemRunStatus(status),
            outcome=str(outcome),
            output_bindings=tuple(outputs),
            evidence_refs=tuple(evidence_refs),
            blocker_ids=tuple(blocker_ids),
            ended_at=time.time(),
        )

    def suspend(
        self,
        *,
        blocker_ids: Sequence[str] = (),
    ) -> "WorkItemRun":
        return replace(
            self,
            status=WorkItemRunStatus.WAITING,
            blocker_ids=_strings(blocker_ids),
            ended_at=0.0,
        )

    def supersede(self, reason: str) -> "WorkItemRun":
        return replace(
            self,
            status=WorkItemRunStatus.SUPERSEDED,
            outcome=str(reason),
            ended_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "work_item_id": self.work_item_id,
            "run_number": self.run_number,
            "reason": WorkItemRunReason(self.reason).value,
            "reason_detail": self.reason_detail,
            "status": WorkItemRunStatus(self.status).value,
            "executor_member_id": self.executor_member_id,
            "runtime_task_id": self.runtime_task_id,
            "session_id": self.session_id,
            "workspace_ref": self.workspace_ref,
            "environment_ref": self.environment_ref,
            "input_bindings": [
                item.to_dict() for item in self.input_bindings
            ],
            "output_bindings": [
                item.to_dict() for item in self.output_bindings
            ],
            "evidence_refs": list(self.evidence_refs),
            "blocker_ids": list(self.blocker_ids),
            "cost_usd": self.cost_usd,
            "usage_known": self.usage_known,
            "outcome": self.outcome,
            "plan_revision_id": self.plan_revision_id,
            "requirement_revision_id": self.requirement_revision_id,
            "requirement_digest": self.requirement_digest,
            "authority_snapshot": (
                self.authority_snapshot.to_dict()
                if self.authority_snapshot is not None else None),
            "trace_context": (
                self.trace_context.to_dict()
                if self.trace_context is not None else None),
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "WorkItemRun":
        inputs = raw.get("input_bindings")
        outputs = raw.get("output_bindings")
        authority_raw = raw.get("authority_snapshot")
        trace_raw = raw.get("trace_context")
        return cls(
            run_id=str(raw.get("run_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            run_number=int(str(raw.get("run_number") or 1)),
            reason=str(raw.get("reason") or "initial"),
            reason_detail=str(raw.get("reason_detail") or ""),
            status=str(raw.get("status") or "running"),
            executor_member_id=str(
                raw.get("executor_member_id") or ""),
            runtime_task_id=str(raw.get("runtime_task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            workspace_ref=str(raw.get("workspace_ref") or ""),
            environment_ref=str(raw.get("environment_ref") or ""),
            input_bindings=tuple(
                WorkItemInputArtifactBinding.from_dict(item)
                for item in (
                    inputs if isinstance(inputs, list) else ())
                if isinstance(item, Mapping)
            ),
            output_bindings=tuple(
                WorkItemOutputArtifactBinding.from_dict(item)
                for item in (
                    outputs if isinstance(outputs, list) else ())
                if isinstance(item, Mapping)
            ),
            evidence_refs=_strings(raw.get("evidence_refs")),
            blocker_ids=_strings(raw.get("blocker_ids")),
            cost_usd=float(str(raw.get("cost_usd") or 0.0)),
            usage_known=bool(raw.get("usage_known", True)),
            outcome=str(raw.get("outcome") or ""),
            plan_revision_id=str(raw.get("plan_revision_id") or ""),
            requirement_revision_id=str(
                raw.get("requirement_revision_id") or ""),
            requirement_digest=str(
                raw.get("requirement_digest") or ""),
            authority_snapshot=(
                WorkItemAuthoritySnapshot.from_dict(authority_raw)
                if isinstance(authority_raw, Mapping) else None),
            trace_context=(
                TeamTraceContext.from_dict(trace_raw)
                if isinstance(trace_raw, Mapping) else None),
            started_at=float(str(raw.get("started_at") or 0.0)),
            ended_at=float(str(raw.get("ended_at") or 0.0)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class WorkItemBlocker:
    blocker_id: str
    work_item_id: str
    kind: WorkItemBlockerKind | str
    reason: str
    required_condition: str = ""
    wait_kind: str = ""
    resume_token: str = ""
    deadline_at: float | None = None
    status: WorkItemBlockerStatus | str = WorkItemBlockerStatus.OPEN
    evidence_refs: tuple[str, ...] = ()
    created_at: float = field(default_factory=time.time)
    resolved_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "blocker_id",
            str(self.blocker_id or f"work-blocker-{uuid4().hex[:16]}"),
        )
        for name in (
            "blocker_id", "work_item_id", "reason",
            "required_condition", "wait_kind", "resume_token",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.work_item_id or not self.reason:
            raise ValueError("WorkItemBlocker 缺少 work_item/reason")
        object.__setattr__(
            self, "kind", WorkItemBlockerKind(self.kind))
        object.__setattr__(
            self, "status", WorkItemBlockerStatus(self.status))
        if self.deadline_at is not None:
            object.__setattr__(
                self, "deadline_at", max(0.0, float(self.deadline_at)))
        object.__setattr__(
            self, "evidence_refs", _strings(self.evidence_refs))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "resolved_at", max(0.0, float(self.resolved_at)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def resolve(self) -> "WorkItemBlocker":
        return replace(
            self,
            status=WorkItemBlockerStatus.RESOLVED,
            resolved_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "blocker_id": self.blocker_id,
            "work_item_id": self.work_item_id,
            "kind": WorkItemBlockerKind(self.kind).value,
            "reason": self.reason,
            "required_condition": self.required_condition,
            "wait_kind": self.wait_kind,
            "resume_token": self.resume_token,
            "deadline_at": self.deadline_at,
            "status": WorkItemBlockerStatus(self.status).value,
            "evidence_refs": list(self.evidence_refs),
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "WorkItemBlocker":
        deadline = raw.get("deadline_at")
        return cls(
            blocker_id=str(raw.get("blocker_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            kind=str(raw.get("kind") or "other"),
            reason=str(raw.get("reason") or ""),
            required_condition=str(
                raw.get("required_condition") or ""),
            wait_kind=str(raw.get("wait_kind") or ""),
            resume_token=str(raw.get("resume_token") or ""),
            deadline_at=(
                float(str(deadline))
                if deadline not in (None, "") else None),
            status=str(raw.get("status") or "open"),
            evidence_refs=_strings(raw.get("evidence_refs")),
            created_at=float(str(raw.get("created_at") or 0.0)),
            resolved_at=float(str(raw.get("resolved_at") or 0.0)),
            metadata=_mapping(raw.get("metadata")),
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


def _merge_input_bindings(
    existing: Sequence[WorkItemInputArtifactBinding],
    additions: Sequence[WorkItemInputArtifactBinding],
) -> tuple[WorkItemInputArtifactBinding, ...]:
    values = list(existing)
    for binding in additions:
        values = [
            item for item in values
            if item.binding_id != binding.binding_id
            and (not binding.name or item.name != binding.name)
        ]
        values.append(binding)
    return tuple(values)


def _merge_output_bindings(
    existing: Sequence[WorkItemOutputArtifactBinding],
    additions: Sequence[WorkItemOutputArtifactBinding],
) -> tuple[WorkItemOutputArtifactBinding, ...]:
    values: list[WorkItemOutputArtifactBinding] = list(existing)
    for binding in additions:
        previous = next((
            item for item in reversed(values)
            if item.current
            and item.role == binding.role
        ), None)
        supersedes = (
            binding.supersedes_artifact_id
            or (previous.artifact_id if previous is not None else "")
        )
        if previous is not None:
            values = [
                replace(item, current=False)
                if item.binding_id == previous.binding_id else item
                for item in values
            ]
        values = [
            item for item in values
            if item.binding_id != binding.binding_id
            and item.artifact_id != binding.artifact_id
        ]
        values.append(replace(
            binding,
            supersedes_artifact_id=supersedes,
            current=True,
        ))
    return tuple(values)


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
    current_run_id: str = ""
    next_run_reason: WorkItemRunReason | str = WorkItemRunReason.INITIAL
    next_run_reason_detail: str = ""
    plan_revision_id: str = ""
    requirement_revision_id: str = ""
    requirement_digest: str = ""
    input_bindings: tuple[WorkItemInputArtifactBinding, ...] = ()
    output_bindings: tuple[WorkItemOutputArtifactBinding, ...] = ()
    runs: tuple[WorkItemRun, ...] = ()
    blockers: tuple[WorkItemBlocker, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "work_item_id", "objective", "role", "owner_member_id",
            "runtime_task_id", "result_ref", "current_run_id",
            "next_run_reason_detail",
            "plan_revision_id", "requirement_revision_id",
            "requirement_digest",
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
        object.__setattr__(
            self,
            "next_run_reason",
            WorkItemRunReason(self.next_run_reason),
        )
        object.__setattr__(
            self,
            "input_bindings",
            tuple(self.input_bindings or ()),
        )
        object.__setattr__(
            self,
            "output_bindings",
            tuple(self.output_bindings or ()),
        )
        object.__setattr__(self, "runs", tuple(self.runs or ()))
        object.__setattr__(self, "blockers", tuple(self.blockers or ()))
        if not self.current_run_id and self.runs:
            object.__setattr__(
                self, "current_run_id", self.runs[-1].run_id)
        if self.current_run_id and not any(
            item.run_id == self.current_run_id for item in self.runs
        ):
            raise ValueError(
                "TeamWorkItem.current_run_id 不在 Run 历史中")
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    def run(self, run_id: str | None = None) -> WorkItemRun | None:
        resolved = (
            self.current_run_id
            if run_id is None else str(run_id or "").strip())
        return next((
            item for item in reversed(self.runs)
            if item.run_id == resolved
        ), None)

    @property
    def open_blockers(self) -> tuple[WorkItemBlocker, ...]:
        return tuple(
            item for item in self.blockers
            if item.status is WorkItemBlockerStatus.OPEN
        )

    @property
    def current_outputs(
        self,
    ) -> tuple[WorkItemOutputArtifactBinding, ...]:
        return tuple(
            item for item in self.output_bindings if item.current)

    @property
    def known_cost_usd(self) -> float:
        return round(sum(item.cost_usd for item in self.runs), 8)

    @property
    def state_digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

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
        current_run_id: str | None = None,
        next_run_reason: WorkItemRunReason | str | None = None,
        next_run_reason_detail: str | None = None,
        plan_revision_id: str | None = None,
        requirement_revision_id: str | None = None,
        requirement_digest: str | None = None,
        input_bindings: Sequence[WorkItemInputArtifactBinding] = (),
        output_bindings: Sequence[WorkItemOutputArtifactBinding] = (),
        run: WorkItemRun | None = None,
        blocker: WorkItemBlocker | None = None,
        increment_attempt: bool = False,
    ) -> "TeamWorkItem":
        runs = list(self.runs)
        if run is not None:
            runs = [
                item for item in runs if item.run_id != run.run_id
            ]
            runs.append(run)
        merged_inputs = _merge_input_bindings(
            self.input_bindings, input_bindings)
        merged_outputs = _merge_output_bindings(
            self.output_bindings, output_bindings)
        blockers = list(self.blockers)
        if blocker is not None:
            blockers = [
                item for item in blockers
                if item.blocker_id != blocker.blocker_id
            ]
            blockers.append(blocker)
        resolved_run_id = (
            self.current_run_id
            if current_run_id is None else current_run_id)
        if run is not None and current_run_id is None:
            resolved_run_id = run.run_id
        if merged_outputs != self.output_bindings:
            runs = [
                replace(item, output_bindings=tuple(
                    binding for binding in merged_outputs
                    if binding.run_id in {"", item.run_id}))
                if item.run_id == resolved_run_id else item
                for item in runs
            ]
        if merged_inputs != self.input_bindings:
            runs = [
                replace(item, input_bindings=merged_inputs)
                if item.run_id == resolved_run_id else item
                for item in runs
            ]
        projected_refs = (
            self.artifact_refs
            if artifact_refs is None else _strings(artifact_refs))
        projected_refs = _strings((
            *projected_refs,
            *(item.artifact_id for item in merged_outputs),
        ))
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
            artifact_refs=projected_refs,
            evidence_refs=(
                self.evidence_refs
                if evidence_refs is None else _strings(evidence_refs)),
            handoffs=(
                self.handoffs + (handoff,) if handoff is not None
                else self.handoffs),
            reviews=(
                self.reviews + (review,) if review is not None
                else self.reviews),
            current_run_id=resolved_run_id,
            next_run_reason=(
                self.next_run_reason
                if next_run_reason is None
                else WorkItemRunReason(next_run_reason)),
            next_run_reason_detail=(
                self.next_run_reason_detail
                if next_run_reason_detail is None
                else str(next_run_reason_detail or "").strip()),
            plan_revision_id=(
                self.plan_revision_id
                if plan_revision_id is None
                else str(plan_revision_id or "").strip()),
            requirement_revision_id=(
                self.requirement_revision_id
                if requirement_revision_id is None
                else str(requirement_revision_id or "").strip()),
            requirement_digest=(
                self.requirement_digest
                if requirement_digest is None
                else str(requirement_digest or "").strip()),
            input_bindings=merged_inputs,
            output_bindings=merged_outputs,
            runs=tuple(runs),
            blockers=tuple(blockers),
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
            "current_run_id": self.current_run_id,
            "next_run_reason": WorkItemRunReason(
                self.next_run_reason).value,
            "next_run_reason_detail": self.next_run_reason_detail,
            "plan_revision_id": self.plan_revision_id,
            "requirement_revision_id": self.requirement_revision_id,
            "requirement_digest": self.requirement_digest,
            "input_bindings": [
                item.to_dict() for item in self.input_bindings
            ],
            "output_bindings": [
                item.to_dict() for item in self.output_bindings
            ],
            "runs": [item.to_dict() for item in self.runs],
            "blockers": [item.to_dict() for item in self.blockers],
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamWorkItem":
        handoffs_raw = raw.get("handoffs")
        assignment_raw = raw.get("assignment")
        reviews_raw = raw.get("reviews")
        inputs_raw = raw.get("input_bindings")
        outputs_raw = raw.get("output_bindings")
        runs_raw = raw.get("runs")
        blockers_raw = raw.get("blockers")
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
            current_run_id=str(raw.get("current_run_id") or ""),
            next_run_reason=str(raw.get("next_run_reason") or "initial"),
            next_run_reason_detail=str(
                raw.get("next_run_reason_detail") or ""),
            plan_revision_id=str(raw.get("plan_revision_id") or ""),
            requirement_revision_id=str(
                raw.get("requirement_revision_id") or ""),
            requirement_digest=str(
                raw.get("requirement_digest") or ""),
            input_bindings=tuple(
                WorkItemInputArtifactBinding.from_dict(item)
                for item in (
                    inputs_raw if isinstance(inputs_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            output_bindings=tuple(
                WorkItemOutputArtifactBinding.from_dict(item)
                for item in (
                    outputs_raw if isinstance(outputs_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            runs=tuple(
                WorkItemRun.from_dict(item)
                for item in (
                    runs_raw if isinstance(runs_raw, list) else ())
                if isinstance(item, Mapping)
            ),
            blockers=tuple(
                WorkItemBlocker.from_dict(item)
                for item in (
                    blockers_raw if isinstance(blockers_raw, list) else ())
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
    state_ref: str = ""
    artifact_refs: tuple[str, ...] = ()
    revision_ids: tuple[str, ...] = ()
    authority_effect: str = "none"
    deduplication_key: str = ""
    delivery_status: TeamMessageDeliveryStatus | str = (
        TeamMessageDeliveryStatus.PENDING)
    delivery_attempt: int = 0
    transport_receipt_id: str = ""
    transport_receipt: TeamMessageTransportReceipt | None = None
    retry_at: float = 0.0
    last_error: str = ""
    delivered_at: float = 0.0
    acknowledged_at: float = 0.0
    trace_context: TeamTraceContext | None = None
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
            "interface_id", "state_ref", "authority_effect",
            "deduplication_key", "transport_receipt_id", "last_error",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "kind", TeamMessageKind(self.kind))
        object.__setattr__(
            self, "visibility", TeamMessageVisibility(self.visibility))
        object.__setattr__(
            self,
            "delivery_status",
            TeamMessageDeliveryStatus(self.delivery_status),
        )
        receipt = self.transport_receipt
        if isinstance(receipt, Mapping):
            receipt = TeamMessageTransportReceipt.from_dict(receipt)
        if receipt is not None and not isinstance(
            receipt, TeamMessageTransportReceipt
        ):
            raise TypeError("TeamMessage.transport_receipt 类型无效")
        object.__setattr__(self, "transport_receipt", receipt)
        if not self.team_id or not self.recipient_member_id:
            raise ValueError("TeamMessage 缺少 team/recipient")
        object.__setattr__(self, "payload", _mapping(self.payload))
        object.__setattr__(
            self, "visible_member_ids", _strings(self.visible_member_ids))
        object.__setattr__(
            self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(
            self, "revision_ids", _strings(self.revision_ids))
        object.__setattr__(
            self, "delivered_at", max(0.0, float(self.delivered_at)))
        object.__setattr__(
            self, "delivery_attempt",
            max(0, int(self.delivery_attempt)))
        object.__setattr__(
            self, "retry_at", max(0.0, float(self.retry_at)))
        object.__setattr__(
            self, "acknowledged_at",
            max(0.0, float(self.acknowledged_at)))
        trace_context = self.trace_context
        if isinstance(trace_context, Mapping):
            trace_context = TeamTraceContext.from_dict(trace_context)
        if trace_context is not None and not isinstance(
            trace_context, TeamTraceContext
        ):
            raise TypeError("TeamMessage.trace_context 类型无效")
        object.__setattr__(self, "trace_context", trace_context)
        if (
            self.delivery_status is TeamMessageDeliveryStatus.PENDING
            and self.delivered_at > 0.0
        ):
            object.__setattr__(
                self,
                "delivery_status",
                TeamMessageDeliveryStatus.DELIVERED,
            )
            object.__setattr__(
                self,
                "acknowledged_at",
                self.acknowledged_at or self.delivered_at,
            )
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def pending(self) -> bool:
        return self.delivery_status not in {
            TeamMessageDeliveryStatus.DELIVERED,
            TeamMessageDeliveryStatus.DEAD_LETTER,
        }

    def begin_delivery(self) -> "TeamMessage":
        return replace(
            self,
            delivery_status=TeamMessageDeliveryStatus.DELIVERING,
            delivery_attempt=self.delivery_attempt + 1,
            retry_at=0.0,
            last_error="",
            delivered_at=0.0,
            acknowledged_at=0.0,
            transport_receipt=None,
        )

    def mark_delivered(
        self,
        receipt_id: str | TeamMessageTransportReceipt = "",
        *,
        now: float | None = None,
    ) -> "TeamMessage":
        current = time.time() if now is None else float(now)
        receipt = (
            receipt_id
            if isinstance(receipt_id, TeamMessageTransportReceipt)
            else TeamMessageTransportReceipt(
                receipt_id=receipt_id,
                disposition=TransportDisposition.DELIVERED,
            )
        )
        return replace(
            self,
            delivery_status=TeamMessageDeliveryStatus.DELIVERED,
            transport_receipt_id=receipt.receipt_id,
            transport_receipt=receipt,
            delivered_at=current,
            acknowledged_at=current,
            retry_at=0.0,
            last_error="",
        )

    def mark_delivery_failed(
        self,
        error: str,
        *,
        retry_at: float,
        max_attempts: int,
        receipt: TeamMessageTransportReceipt | None = None,
    ) -> "TeamMessage":
        dead = self.delivery_attempt >= max(1, int(max_attempts))
        return replace(
            self,
            delivery_status=(
                TeamMessageDeliveryStatus.DEAD_LETTER
                if dead else TeamMessageDeliveryStatus.RETRY_WAIT
            ),
            retry_at=0.0 if dead else max(0.0, float(retry_at)),
            last_error=str(error or "delivery failed"),
            transport_receipt_id=(
                receipt.receipt_id if receipt is not None else ""),
            transport_receipt=receipt,
            delivered_at=0.0,
            acknowledged_at=0.0,
        )

    def mark_delivery_rejected(
        self,
        error: str,
        *,
        receipt: TeamMessageTransportReceipt | None = None,
    ) -> "TeamMessage":
        return replace(
            self,
            delivery_status=TeamMessageDeliveryStatus.DEAD_LETTER,
            retry_at=0.0,
            last_error=str(error or "delivery rejected"),
            transport_receipt_id=(
                receipt.receipt_id if receipt is not None else ""),
            transport_receipt=receipt,
            delivered_at=0.0,
            acknowledged_at=0.0,
        )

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
            "state_ref": self.state_ref,
            "artifact_refs": list(self.artifact_refs),
            "revision_ids": list(self.revision_ids),
            "authority_effect": self.authority_effect,
            "deduplication_key": self.deduplication_key,
            "delivery_status": TeamMessageDeliveryStatus(
                self.delivery_status).value,
            "delivery_attempt": self.delivery_attempt,
            "transport_receipt_id": self.transport_receipt_id,
            "transport_receipt": (
                self.transport_receipt.to_dict()
                if self.transport_receipt is not None else None),
            "retry_at": self.retry_at,
            "last_error": self.last_error,
            "delivered_at": self.delivered_at,
            "acknowledged_at": self.acknowledged_at,
            "trace_context": (
                self.trace_context.to_dict()
                if self.trace_context is not None else None),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamMessage":
        trace_raw = raw.get("trace_context")
        receipt_raw = raw.get("transport_receipt")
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
            state_ref=str(raw.get("state_ref") or ""),
            artifact_refs=_strings(raw.get("artifact_refs")),
            revision_ids=_strings(raw.get("revision_ids")),
            authority_effect=str(raw.get("authority_effect") or "none"),
            deduplication_key=str(raw.get("deduplication_key") or ""),
            delivery_status=str(raw.get("delivery_status") or "pending"),
            delivery_attempt=int(
                str(raw.get("delivery_attempt") or 0)),
            transport_receipt_id=str(
                raw.get("transport_receipt_id") or ""),
            transport_receipt=(
                TeamMessageTransportReceipt.from_dict(receipt_raw)
                if isinstance(receipt_raw, Mapping) else None),
            retry_at=float(str(raw.get("retry_at") or 0.0)),
            last_error=str(raw.get("last_error") or ""),
            delivered_at=float(str(raw.get("delivered_at") or 0.0)),
            acknowledged_at=float(
                str(raw.get("acknowledged_at") or 0.0)),
            trace_context=(
                TeamTraceContext.from_dict(trace_raw)
                if isinstance(trace_raw, Mapping) else None),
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
    communication_contract: CommunicationContract = field(
        default_factory=CommunicationContract)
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
        communication = self.communication_contract
        if isinstance(communication, Mapping):
            communication = CommunicationContract.from_dict(communication)
        if not isinstance(communication, CommunicationContract):
            raise TypeError(
                "MemberAdapterManifest.communication_contract 类型无效")
        object.__setattr__(
            self, "communication_contract", communication)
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
            "communication_contract": (
                self.communication_contract.to_dict()),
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
            communication_contract=CommunicationContract.from_dict(
                _mapping(raw.get("communication_contract"))),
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
    communication_contract: CommunicationContract = field(
        default_factory=CommunicationContract)
    communication_negotiation: CommunicationNegotiation | None = None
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
        communication = self.communication_contract
        if isinstance(communication, Mapping):
            communication = CommunicationContract.from_dict(communication)
        if not isinstance(communication, CommunicationContract):
            raise TypeError(
                "TeamMemberRuntimeBinding.communication_contract 类型无效")
        object.__setattr__(
            self, "communication_contract", communication)
        negotiation = self.communication_negotiation
        if isinstance(negotiation, Mapping):
            negotiation = CommunicationNegotiation.from_dict(negotiation)
        if negotiation is not None and not isinstance(
            negotiation, CommunicationNegotiation
        ):
            raise TypeError(
                "TeamMemberRuntimeBinding.communication_negotiation 类型无效")
        object.__setattr__(
            self, "communication_negotiation", negotiation)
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
            "communication_contract": (
                self.communication_contract.to_dict()),
            "communication_negotiation": (
                self.communication_negotiation.to_dict()
                if self.communication_negotiation is not None else None),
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
            communication_contract=CommunicationContract.from_dict(
                _mapping(raw.get("communication_contract"))),
            communication_negotiation=(
                CommunicationNegotiation.from_dict(
                    _mapping(raw.get("communication_negotiation")))
                if isinstance(
                    raw.get("communication_negotiation"), Mapping)
                else None),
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
    stop_policy: TeamStopPolicy = field(default_factory=TeamStopPolicy)
    observability_policy: TeamObservabilityPolicy = field(
        default_factory=TeamObservabilityPolicy)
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
        stop_policy = self.stop_policy
        if not isinstance(stop_policy, TeamStopPolicy):
            stop_policy = TeamStopPolicy.from_dict(stop_policy)
        object.__setattr__(self, "stop_policy", stop_policy)
        observability_policy = self.observability_policy
        if isinstance(observability_policy, Mapping):
            observability_policy = TeamObservabilityPolicy.from_dict(
                observability_policy)
        if not isinstance(
            observability_policy, TeamObservabilityPolicy
        ):
            raise TypeError(
                "TeamManifest.observability_policy 类型无效")
        object.__setattr__(
            self, "observability_policy", observability_policy)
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
            "stop_policy": self.stop_policy.to_dict(),
            "observability_policy": (
                self.observability_policy.to_dict()),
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
        stop_policy_raw = raw.get("stop_policy")
        observability_raw = raw.get("observability_policy")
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
            stop_policy=TeamStopPolicy.from_dict(
                stop_policy_raw
                if isinstance(stop_policy_raw, Mapping)
                else {}),
            observability_policy=TeamObservabilityPolicy.from_dict(
                observability_raw
                if isinstance(observability_raw, Mapping)
                else {}),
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
    revisions: tuple[TeamRevision, ...] = ()
    status: TeamStatus | str = TeamStatus.ACTIVE
    plan_revision_id: str = ""
    requirement_revision_id: str = ""
    requirement_digest: str = ""
    no_progress_rounds: int = 0
    last_progress_at: float = 0.0
    stop_decision: TeamStopDecision = field(
        default_factory=lambda: TeamStopDecision(should_stop=False))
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
        for name in (
            "plan_revision_id", "requirement_revision_id",
            "requirement_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "no_progress_rounds",
            max(0, int(self.no_progress_rounds)))
        object.__setattr__(
            self, "last_progress_at",
            max(0.0, float(self.last_progress_at)))
        stop_decision = self.stop_decision
        if not isinstance(stop_decision, TeamStopDecision):
            raw_stop = (
                stop_decision if isinstance(stop_decision, Mapping)
                else {})
            stop_decision = TeamStopDecision(
                should_stop=bool(raw_stop.get("should_stop", False)),
                reasons=_strings(raw_stop.get("reasons")),
                action=str(raw_stop.get("action") or "needs_user"),
            )
        object.__setattr__(self, "stop_decision", stop_decision)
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
        object.__setattr__(self, "revisions", tuple(self.revisions))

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

    @property
    def total_run_count(self) -> int:
        return sum(len(item.runs) for item in self.work_items)

    @property
    def known_cost_usd(self) -> float:
        return round(
            sum(item.known_cost_usd for item in self.work_items), 8)

    @property
    def open_work_item_blockers(self) -> tuple[WorkItemBlocker, ...]:
        return tuple(
            blocker
            for item in self.work_items
            for blocker in item.open_blockers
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
            "revisions": [
                item.to_dict() for item in self.revisions
            ],
            "status": TeamStatus(self.status).value,
            "plan_revision_id": self.plan_revision_id,
            "requirement_revision_id": self.requirement_revision_id,
            "requirement_digest": self.requirement_digest,
            "no_progress_rounds": self.no_progress_rounds,
            "last_progress_at": self.last_progress_at,
            "stop_decision": self.stop_decision.to_dict(),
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

        stop_raw = raw.get("stop_decision")
        stop_mapping = stop_raw if isinstance(stop_raw, Mapping) else {}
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
            revisions=tuple(
                TeamRevision.from_dict(item)
                for item in records("revisions")),
            status=str(raw.get("status") or "active"),
            plan_revision_id=str(
                raw.get("plan_revision_id") or ""),
            requirement_revision_id=str(
                raw.get("requirement_revision_id") or ""),
            requirement_digest=str(
                raw.get("requirement_digest") or ""),
            no_progress_rounds=int(
                str(raw.get("no_progress_rounds") or 0)),
            last_progress_at=float(
                str(raw.get("last_progress_at") or 0.0)),
            stop_decision=TeamStopDecision(
                should_stop=bool(stop_mapping.get("should_stop", False)),
                reasons=_strings(stop_mapping.get("reasons")),
                action=str(stop_mapping.get("action") or "needs_user"),
            ),
            accepted_by=str(raw.get("accepted_by") or ""),
            accepted_at=float(str(raw.get("accepted_at") or 0.0)),
            acceptance_evidence=_strings(
                raw.get("acceptance_evidence")),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


@dataclass(frozen=True)
class TeamContextDependency:
    work_item_id: str
    status: TeamWorkItemStatus | str
    result_ref: str = ""
    output_bindings: tuple[WorkItemOutputArtifactBinding, ...] = ()
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "work_item_id",
            str(self.work_item_id or "").strip())
        if not self.work_item_id:
            raise ValueError("TeamContextDependency.work_item_id 不能为空")
        object.__setattr__(
            self, "status", TeamWorkItemStatus(self.status))
        object.__setattr__(
            self, "result_ref",
            str(self.result_ref or "").strip())
        object.__setattr__(
            self, "output_bindings",
            tuple(item for item in self.output_bindings if item.current))
        object.__setattr__(
            self, "evidence_refs", _strings(self.evidence_refs))

    def to_dict(self) -> dict[str, object]:
        return {
            "work_item_id": self.work_item_id,
            "status": TeamWorkItemStatus(self.status).value,
            "result_ref": self.result_ref,
            "output_bindings": [
                item.to_dict() for item in self.output_bindings
            ],
            "evidence_refs": list(self.evidence_refs),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "TeamContextDependency":
        outputs = raw.get("output_bindings")
        return cls(
            work_item_id=str(raw.get("work_item_id") or ""),
            status=str(raw.get("status") or "pending"),
            result_ref=str(raw.get("result_ref") or ""),
            output_bindings=tuple(
                WorkItemOutputArtifactBinding.from_dict(item)
                for item in (
                    outputs if isinstance(outputs, list) else ())
                if isinstance(item, Mapping)
            ),
            evidence_refs=_strings(raw.get("evidence_refs")),
        )


@dataclass(frozen=True)
class TeamContextOmission:
    source: str
    reason: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "source", str(self.source or "").strip())
        object.__setattr__(
            self, "reason", str(self.reason or "").strip())
        if not self.source or not self.reason:
            raise ValueError("TeamContextOmission 缺少 source/reason")

    def to_dict(self) -> dict[str, str]:
        return {"source": self.source, "reason": self.reason}


@dataclass(frozen=True)
class TeamContextView:
    team_id: str
    member_id: str
    work_item_id: str
    team_status: TeamStatus | str
    team_objective: str
    work_objective: str
    role: str = ""
    run_id: str = ""
    team_manifest_version: int = 1
    membership_revision_id: str = ""
    constraints: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    required_evidence: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    plan_revision_id: str = ""
    requirement_revision_id: str = ""
    requirement_digest: str = ""
    input_bindings: tuple[WorkItemInputArtifactBinding, ...] = ()
    output_bindings: tuple[WorkItemOutputArtifactBinding, ...] = ()
    dependencies: tuple[TeamContextDependency, ...] = ()
    blockers: tuple[WorkItemBlocker, ...] = ()
    handoff: TeamHandoff | None = None
    omitted_sources: tuple[TeamContextOmission, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "team_id", "member_id", "work_item_id", "team_objective",
            "work_objective", "role", "run_id",
            "membership_revision_id", "plan_revision_id",
            "requirement_revision_id", "requirement_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if (
            not self.team_id
            or not self.member_id
            or not self.work_item_id
            or not self.team_objective
            or not self.work_objective
        ):
            raise ValueError(
                "TeamContextView 缺少 team/member/work/objective")
        object.__setattr__(
            self, "team_status", TeamStatus(self.team_status))
        object.__setattr__(
            self, "team_manifest_version",
            max(1, int(self.team_manifest_version)))
        for name in (
            "constraints", "acceptance_criteria", "required_evidence",
            "allowed_tools",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        object.__setattr__(
            self, "input_bindings", tuple(self.input_bindings))
        object.__setattr__(
            self, "output_bindings",
            tuple(item for item in self.output_bindings if item.current))
        object.__setattr__(
            self, "dependencies", tuple(self.dependencies))
        object.__setattr__(
            self, "blockers",
            tuple(
                item for item in self.blockers
                if item.status is WorkItemBlockerStatus.OPEN),
        )
        handoff = self.handoff
        if not isinstance(handoff, TeamHandoff) and isinstance(
            handoff, Mapping
        ):
            handoff = TeamHandoff.from_dict(handoff)
        object.__setattr__(self, "handoff", handoff)
        object.__setattr__(
            self, "omitted_sources", tuple(self.omitted_sources))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(include_digest=False),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    @property
    def artifact_refs(self) -> tuple[str, ...]:
        return _strings((
            *(item.artifact_id for item in self.input_bindings),
            *(item.artifact_id for item in self.output_bindings),
            *(
                item.artifact_id
                for dependency in self.dependencies
                for item in dependency.output_bindings
            ),
        ))

    @classmethod
    def from_state(
        cls,
        state: TeamState,
        *,
        member_id: str,
        work_item_id: str,
    ) -> "TeamContextView":
        member = state.manifest.member(member_id)
        item = state.work_item(work_item_id)
        if member is None:
            raise KeyError(member_id)
        if item is None:
            raise KeyError(work_item_id)
        dependency_ids = set(item.depends_on)
        dependencies = tuple(
            TeamContextDependency(
                work_item_id=dependency.work_item_id,
                status=dependency.status,
                result_ref=dependency.result_ref,
                output_bindings=dependency.current_outputs,
                evidence_refs=dependency.evidence_refs,
            )
            for dependency in state.work_items
            if dependency.work_item_id in dependency_ids
        )
        handoff = next((
            current for current in reversed(item.handoffs)
            if current.to_member_id == member_id
        ), None)
        allowed_artifact_ids = {
            *(binding.artifact_id for binding in item.input_bindings),
            *(binding.artifact_id for binding in item.current_outputs),
            *(
                binding.artifact_id
                for dependency in dependencies
                for binding in dependency.output_bindings
            ),
        }
        if handoff is not None:
            handoff = replace(
                handoff,
                artifact_refs=tuple(
                    artifact_id for artifact_id in handoff.artifact_refs
                    if artifact_id in allowed_artifact_ids),
                output_bindings=tuple(
                    binding for binding in handoff.output_bindings
                    if binding.artifact_id in allowed_artifact_ids),
            )
        membership = state.latest_membership(member_id)
        return cls(
            team_id=state.manifest.team_id,
            member_id=member_id,
            work_item_id=work_item_id,
            run_id=item.current_run_id,
            team_status=state.status,
            team_manifest_version=state.manifest.version,
            membership_revision_id=(
                membership.revision_id if membership is not None else ""),
            team_objective=state.manifest.objective,
            work_objective=item.objective,
            role=item.role or member.role,
            constraints=state.manifest.constraints,
            acceptance_criteria=(
                item.acceptance_criteria
                or state.manifest.acceptance_criteria),
            required_evidence=(
                item.required_evidence
                or state.manifest.required_evidence),
            allowed_tools=member.allowed_tools,
            plan_revision_id=item.plan_revision_id,
            requirement_revision_id=item.requirement_revision_id,
            requirement_digest=item.requirement_digest,
            input_bindings=item.input_bindings,
            output_bindings=item.current_outputs,
            dependencies=dependencies,
            blockers=item.open_blockers,
            handoff=handoff,
            omitted_sources=(
                TeamContextOmission(
                    "team.history",
                    "full conversation and raw tool history are not shared"),
                TeamContextOmission(
                    "team.unrelated_work_items",
                    "not assigned, depended on, or exposed by an interface"),
                TeamContextOmission(
                    "team.historical_runs",
                    "prior runs remain in Team State but are not prompt facts"),
                TeamContextOmission(
                    "team.superseded_artifacts",
                    "only current Artifact bindings are selected"),
            ),
            metadata={
                "team_topology": TeamTopology(
                    state.manifest.topology).value,
                "member_capabilities": list(member.capabilities),
                "member_permission_mode": member.permission_mode,
            },
        )

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "team_id": self.team_id,
            "member_id": self.member_id,
            "work_item_id": self.work_item_id,
            "team_status": TeamStatus(self.team_status).value,
            "team_objective": self.team_objective,
            "work_objective": self.work_objective,
            "role": self.role,
            "run_id": self.run_id,
            "team_manifest_version": self.team_manifest_version,
            "membership_revision_id": self.membership_revision_id,
            "constraints": list(self.constraints),
            "acceptance_criteria": list(self.acceptance_criteria),
            "required_evidence": list(self.required_evidence),
            "allowed_tools": list(self.allowed_tools),
            "plan_revision_id": self.plan_revision_id,
            "requirement_revision_id": self.requirement_revision_id,
            "requirement_digest": self.requirement_digest,
            "input_bindings": [
                item.to_dict() for item in self.input_bindings
            ],
            "output_bindings": [
                item.to_dict() for item in self.output_bindings
            ],
            "dependencies": [
                item.to_dict() for item in self.dependencies
            ],
            "blockers": [item.to_dict() for item in self.blockers],
            "handoff": (
                self.handoff.to_dict()
                if self.handoff is not None else None),
            "omitted_sources": [
                item.to_dict() for item in self.omitted_sources
            ],
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }
        if include_digest:
            payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamContextView":
        inputs = raw.get("input_bindings")
        outputs = raw.get("output_bindings")
        dependencies = raw.get("dependencies")
        blockers = raw.get("blockers")
        omissions = raw.get("omitted_sources")
        handoff_raw = raw.get("handoff")
        view = cls(
            team_id=str(raw.get("team_id") or ""),
            member_id=str(raw.get("member_id") or ""),
            work_item_id=str(raw.get("work_item_id") or ""),
            team_status=str(raw.get("team_status") or "active"),
            team_objective=str(raw.get("team_objective") or ""),
            work_objective=str(raw.get("work_objective") or ""),
            role=str(raw.get("role") or ""),
            run_id=str(raw.get("run_id") or ""),
            team_manifest_version=int(
                str(raw.get("team_manifest_version") or 1)),
            membership_revision_id=str(
                raw.get("membership_revision_id") or ""),
            constraints=_strings(raw.get("constraints")),
            acceptance_criteria=_strings(
                raw.get("acceptance_criteria")),
            required_evidence=_strings(raw.get("required_evidence")),
            allowed_tools=_strings(raw.get("allowed_tools")),
            plan_revision_id=str(raw.get("plan_revision_id") or ""),
            requirement_revision_id=str(
                raw.get("requirement_revision_id") or ""),
            requirement_digest=str(
                raw.get("requirement_digest") or ""),
            input_bindings=tuple(
                WorkItemInputArtifactBinding.from_dict(item)
                for item in (
                    inputs if isinstance(inputs, list) else ())
                if isinstance(item, Mapping)
            ),
            output_bindings=tuple(
                WorkItemOutputArtifactBinding.from_dict(item)
                for item in (
                    outputs if isinstance(outputs, list) else ())
                if isinstance(item, Mapping)
            ),
            dependencies=tuple(
                TeamContextDependency.from_dict(item)
                for item in (
                    dependencies if isinstance(dependencies, list) else ())
                if isinstance(item, Mapping)
            ),
            blockers=tuple(
                WorkItemBlocker.from_dict(item)
                for item in (
                    blockers if isinstance(blockers, list) else ())
                if isinstance(item, Mapping)
            ),
            handoff=(
                TeamHandoff.from_dict(handoff_raw)
                if isinstance(handoff_raw, Mapping) else None),
            omitted_sources=tuple(
                TeamContextOmission(
                    source=str(item.get("source") or ""),
                    reason=str(item.get("reason") or ""),
                )
                for item in (
                    omissions if isinstance(omissions, list) else ())
                if isinstance(item, Mapping)
            ),
            metadata=_mapping(raw.get("metadata")),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )
        expected = str(raw.get("digest") or "")
        if expected and expected != view.digest:
            raise ValueError("TeamContextView.digest 不匹配")
        return view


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
    "TeamContextDependency",
    "TeamContextOmission",
    "TeamContextView",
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
    "TeamMessageDeliveryStatus",
    "TeamMessageKind",
    "TeamMessageVisibility",
    "TeamRevision",
    "TeamRevisionKind",
    "TeamReviewDecision",
    "TeamRoleDefinition",
    "TeamState",
    "TeamStatus",
    "TeamStopAction",
    "TeamStopDecision",
    "TeamStopPolicy",
    "TeamTopology",
    "TeamTopologyDecision",
    "TeamWorkItem",
    "TeamWorkItemStatus",
    "TopologySelectionContext",
    "WorkItemAssignment",
    "WorkItemBlocker",
    "WorkItemBlockerKind",
    "WorkItemBlockerStatus",
    "WorkItemInputArtifactBinding",
    "WorkItemOutputArtifactBinding",
    "WorkItemReview",
    "WorkItemRun",
    "WorkItemRunReason",
    "WorkItemRunStatus",
]
