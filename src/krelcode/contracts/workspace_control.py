"""Workspace fencing metrics and human-approved branch publication."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Self


class WorkspaceFencingEventType(str, Enum):
    FENCE_VALIDATED = "fence_validated"
    FENCE_REJECTED = "fence_rejected"
    STALE_WRITE_REJECTED = "stale_write_rejected"
    GENERATION_CONFLICT = "generation_conflict"
    LEASE_EXPIRED = "lease_expired"
    LEASE_TAKEOVER = "lease_takeover"
    OLD_ENVIRONMENT_REVOKED = "old_environment_revoked"
    OLD_ENVIRONMENT_REVOKE_FAILED = "old_environment_revoke_failed"
    BRANCH_PUBLISH_REQUESTED = "branch_publish_requested"
    BRANCH_PUBLISH_APPROVED = "branch_publish_approved"
    BRANCH_PUBLISH_REJECTED = "branch_publish_rejected"
    BRANCH_PUBLISHED = "branch_published"
    PUBLISH_CONFLICT = "publish_conflict"
    ARTIFACT_METADATA_CONFLICT = "artifact_metadata_conflict"
    PUBLISHED_ARTIFACT_DELETE_REJECTED = (
        "published_artifact_delete_rejected")
    ARTIFACT_LINEAGE_CREATED = "artifact_lineage_created"


@dataclass(frozen=True)
class WorkspaceFencingEvent:
    event_type: WorkspaceFencingEventType | str
    task_id: str = ""
    workspace_id: str = ""
    lease_id: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    environment_id: str = ""
    count: int = 1
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "event_type", WorkspaceFencingEventType(self.event_type))
        for name in (
            "task_id", "workspace_id", "lease_id", "fence_token",
            "environment_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "execution_epoch", max(0, int(self.execution_epoch)))
        object.__setattr__(self, "count", max(1, int(self.count)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "event_type": WorkspaceFencingEventType(self.event_type).value,
            "task_id": self.task_id,
            "workspace_id": self.workspace_id,
            "lease_id": self.lease_id,
            "execution_epoch": self.execution_epoch,
            "fence_token": self.fence_token,
            "environment_id": self.environment_id,
            "count": self.count,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "WorkspaceFencingEvent":
        metadata = raw.get("metadata")
        return cls(
            event_type=str(raw.get("event_type") or ""),
            task_id=str(raw.get("task_id") or ""),
            workspace_id=str(raw.get("workspace_id") or ""),
            lease_id=str(raw.get("lease_id") or ""),
            execution_epoch=_int(raw.get("execution_epoch"), 0),
            fence_token=str(raw.get("fence_token") or ""),
            environment_id=str(raw.get("environment_id") or ""),
            count=_int(raw.get("count"), 1),
            created_at=_float(raw.get("created_at"), 0.0),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class WorkspaceFencingMetrics:
    task_id: str = ""
    workspace_id: str = ""
    total_events: int = 0
    counts: Mapping[str, int] = field(default_factory=dict)
    latest_at: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_id", str(self.task_id or "").strip())
        object.__setattr__(
            self, "workspace_id", str(self.workspace_id or "").strip())
        object.__setattr__(
            self, "total_events", max(0, int(self.total_events)))
        object.__setattr__(
            self,
            "counts",
            MappingProxyType({
                str(key): max(0, int(value))
                for key, value in self.counts.items()
            }),
        )
        object.__setattr__(
            self, "latest_at", max(0.0, float(self.latest_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "workspace_id": self.workspace_id,
            "total_events": self.total_events,
            "counts": dict(self.counts),
            "latest_at": self.latest_at,
        }


class WorkspacePublishStatus(str, Enum):
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    PUBLISHED = "published"
    CONFLICT = "conflict"
    CANCELLED = "cancelled"


class WorkspaceApprovalDecision(str, Enum):
    APPROVED = "approved"
    REJECTED = "rejected"


class WorkspacePublicationError(RuntimeError):
    pass


class WorkspaceApprovalError(WorkspacePublicationError):
    pass


@dataclass(frozen=True)
class WorkspaceBranchPublishProposal:
    workspace_id: str
    branch_id: str
    snapshot: Mapping[str, object]
    proposal_id: str = ""
    task_id: str = ""
    session_id: str = ""
    principal_id: str = ""
    lease_id: str = ""
    base_generation: int = 0
    base_snapshot_digest: str = ""
    execution_epoch: int = 0
    fence_token: str = ""
    artifact_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    requested_by: str = ""
    reason: str = ""
    status: WorkspacePublishStatus | str = (
        WorkspacePublishStatus.PENDING_APPROVAL)
    created_at: float = field(default_factory=time.time)
    expires_at: float | None = None
    approved_by: str = ""
    approved_at: float = 0.0
    published_generation: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "proposal_id",
            str(self.proposal_id or f"wspub-{uuid.uuid4().hex[:16]}"),
        )
        for name in (
            "workspace_id", "branch_id", "task_id", "session_id",
            "principal_id", "lease_id", "base_snapshot_digest",
            "fence_token", "requested_by", "reason", "approved_by",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.workspace_id or not self.branch_id:
            raise ValueError(
                "WorkspaceBranchPublishProposal 缺少 workspace/branch")
        if not self.requested_by:
            object.__setattr__(
                self,
                "requested_by",
                self.principal_id or self.task_id,
            )
        if not self.requested_by:
            raise ValueError(
                "WorkspaceBranchPublishProposal 缺少 requested_by")
        object.__setattr__(
            self,
            "status",
            WorkspacePublishStatus(self.status),
        )
        for name in ("base_generation", "execution_epoch"):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self, "published_generation",
            max(0, int(self.published_generation)))
        object.__setattr__(
            self, "artifact_refs",
            _strings(self.artifact_refs))
        object.__setattr__(
            self, "evidence_refs",
            _strings(self.evidence_refs))
        object.__setattr__(
            self, "snapshot", MappingProxyType(dict(self.snapshot)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", float(self.expires_at))
        object.__setattr__(
            self, "approved_at", max(0.0, float(self.approved_at)))

    @property
    def content_digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(include_workflow_state=False),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")).hexdigest()

    def to_dict(
        self,
        *,
        include_workflow_state: bool = True,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "proposal_id": self.proposal_id,
            "workspace_id": self.workspace_id,
            "branch_id": self.branch_id,
            "task_id": self.task_id,
            "session_id": self.session_id,
            "principal_id": self.principal_id,
            "lease_id": self.lease_id,
            "base_generation": self.base_generation,
            "base_snapshot_digest": self.base_snapshot_digest,
            "execution_epoch": self.execution_epoch,
            "fence_token": self.fence_token,
            "artifact_refs": list(self.artifact_refs),
            "evidence_refs": list(self.evidence_refs),
            "requested_by": self.requested_by,
            "reason": self.reason,
            "snapshot": dict(self.snapshot),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }
        if include_workflow_state:
            payload.update({
                "status": WorkspacePublishStatus(self.status).value,
                "approved_by": self.approved_by,
                "approved_at": self.approved_at,
                "published_generation": self.published_generation,
                "content_digest": self.content_digest,
            })
        return payload

    def approve(self, *, actor: str, at: float | None = None) -> Self:
        approver = str(actor or "").strip()
        if not approver:
            raise WorkspaceApprovalError("Workspace 发布审批人不能为空")
        if approver == self.requested_by:
            raise WorkspaceApprovalError("Workspace 发布禁止自审批")
        if WorkspacePublishStatus(self.status) not in {
            WorkspacePublishStatus.PENDING_APPROVAL,
            WorkspacePublishStatus.CONFLICT,
        }:
            current_status = WorkspacePublishStatus(self.status)
            raise WorkspaceApprovalError(
                f"Workspace 发布不能从 {current_status.value} 审批通过")
        return replace(
            self,
            status=WorkspacePublishStatus.APPROVED,
            approved_by=approver,
            approved_at=float(at if at is not None else time.time()),
        )

    def reject(self, *, actor: str, reason: str = "") -> Self:
        reviewer = str(actor or "").strip()
        if not reviewer:
            raise WorkspaceApprovalError("Workspace 发布审批人不能为空")
        if reviewer == self.requested_by:
            raise WorkspaceApprovalError("Workspace 发布禁止自审批")
        if WorkspacePublishStatus(self.status) not in {
            WorkspacePublishStatus.PENDING_APPROVAL,
            WorkspacePublishStatus.APPROVED,
        }:
            current_status = WorkspacePublishStatus(self.status)
            raise WorkspaceApprovalError(
                f"Workspace 发布不能从 {current_status.value} 拒绝")
        return replace(
            self,
            status=WorkspacePublishStatus.REJECTED,
            approved_by=reviewer,
            approved_at=time.time(),
            metadata={
                **dict(self.metadata),
                "rejection_reason": str(reason or ""),
            },
        )

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "WorkspaceBranchPublishProposal":
        snapshot = raw.get("snapshot")
        metadata = raw.get("metadata")
        return cls(
            proposal_id=str(raw.get("proposal_id") or ""),
            workspace_id=str(raw.get("workspace_id") or ""),
            branch_id=str(raw.get("branch_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            principal_id=str(raw.get("principal_id") or ""),
            lease_id=str(raw.get("lease_id") or ""),
            base_generation=_int(raw.get("base_generation"), 0),
            base_snapshot_digest=str(
                raw.get("base_snapshot_digest") or ""),
            execution_epoch=_int(raw.get("execution_epoch"), 0),
            fence_token=str(raw.get("fence_token") or ""),
            artifact_refs=_strings(raw.get("artifact_refs")),
            evidence_refs=_strings(raw.get("evidence_refs")),
            requested_by=str(raw.get("requested_by") or ""),
            reason=str(raw.get("reason") or ""),
            status=str(
                raw.get("status")
                or WorkspacePublishStatus.PENDING_APPROVAL.value),
            created_at=_float(raw.get("created_at"), 0.0),
            expires_at=(
                _float(raw.get("expires_at"), 0.0)
                if raw.get("expires_at") is not None else None
            ),
            approved_by=str(raw.get("approved_by") or ""),
            approved_at=_float(raw.get("approved_at"), 0.0),
            published_generation=_int(
                raw.get("published_generation"), 0),
            snapshot=(
                dict(snapshot) if isinstance(snapshot, Mapping) else {}),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class WorkspaceBranchPublishApproval:
    proposal_id: str
    proposal_digest: str
    approved_by: str
    decision: WorkspaceApprovalDecision | str
    approval_id: str = ""
    approved_at: float = field(default_factory=time.time)
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "approval_id",
            str(self.approval_id or f"wsapproval-{uuid.uuid4().hex[:16]}"),
        )
        for name in (
            "proposal_id", "proposal_digest", "approved_by", "reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.proposal_id or not self.proposal_digest or not (
            self.approved_by
        ):
            raise ValueError("Workspace 发布审批缺少必要证据")
        object.__setattr__(
            self,
            "decision",
            WorkspaceApprovalDecision(self.decision),
        )
        object.__setattr__(
            self, "approved_at", max(0.0, float(self.approved_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "approval_id": self.approval_id,
            "proposal_id": self.proposal_id,
            "proposal_digest": self.proposal_digest,
            "approved_by": self.approved_by,
            "decision": WorkspaceApprovalDecision(self.decision).value,
            "approved_at": self.approved_at,
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WorkspacePublishResult:
    proposal_id: str
    workspace_id: str
    generation: int
    snapshot_id: str = ""
    published_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "proposal_id": self.proposal_id,
            "workspace_id": self.workspace_id,
            "generation": self.generation,
            "snapshot_id": self.snapshot_id,
            "published_at": self.published_at,
            "metadata": dict(self.metadata),
        }


def _strings(value: object) -> tuple[str, ...]:
    items: tuple[object, ...]
    if isinstance(value, str):
        items = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = tuple(value)
    else:
        items = ()
    return tuple(dict.fromkeys(
        text for item in items if (text := str(item or "").strip())))


def _int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


__all__ = [
    "WorkspaceApprovalDecision",
    "WorkspaceApprovalError",
    "WorkspaceBranchPublishApproval",
    "WorkspaceBranchPublishProposal",
    "WorkspaceFencingEvent",
    "WorkspaceFencingEventType",
    "WorkspaceFencingMetrics",
    "WorkspacePublicationError",
    "WorkspacePublishResult",
    "WorkspacePublishStatus",
]
