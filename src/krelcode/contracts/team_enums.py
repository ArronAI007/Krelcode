"""Enumerated team, work-item, message and adapter states."""

from __future__ import annotations

from enum import Enum

from .team_governance import (
    AuthorityBoundaryRef,
    AuthorityIntersection,
    TeamObservabilityPolicy,
    TeamTraceContext,
    WorkItemAuthoritySnapshot,
)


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


__all__ = [
    "MemberAdapterOperation",
    "MemberAvailability",
    "TeamArtifactStatus",
    "TeamConflictStatus",
    "TeamFindingSeverity",
    "TeamFindingStatus",
    "TeamMemberKind",
    "TeamMembershipStatus",
    "TeamMessageDeliveryStatus",
    "TeamMessageKind",
    "TeamMessageVisibility",
    "TeamReviewDecision",
    "TeamRevisionKind",
    "TeamStatus",
    "TeamStopAction",
    "TeamTopology",
    "TeamWorkItemStatus",
    "WorkItemBlockerKind",
    "WorkItemBlockerStatus",
    "WorkItemRunReason",
    "WorkItemRunStatus",
]
