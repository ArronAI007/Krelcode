"""Work assignment, review, run, blocker and handoff contracts."""
from __future__ import annotations
import hashlib
import json
import time
from uuid import uuid4
from dataclasses import dataclass, field, replace
from typing import Mapping, Sequence
from .delegation_primitives import (
    DelegationKnownContext,
)
from .team_governance import (
    AuthorityBoundaryRef,
    AuthorityIntersection,
    TeamTraceContext,
    WorkItemAuthoritySnapshot,
)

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
    TeamReviewDecision,
    WorkItemBlockerKind,
    WorkItemBlockerStatus,
    WorkItemRunReason,
    WorkItemRunStatus,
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


__all__ = [
    "WorkItemAssignment",
    "WorkItemBlocker",
    "WorkItemInputArtifactBinding",
    "WorkItemOutputArtifactBinding",
    "WorkItemReview",
    "WorkItemRun",
]
