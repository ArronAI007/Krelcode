"""The durable work item aggregate."""
from __future__ import annotations
import hashlib
import json
import time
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
    TeamWorkItemStatus,
    WorkItemBlockerStatus,
    WorkItemRunReason,
)
from .team_handoff import TeamHandoff
from .team_work import (
    WorkItemAssignment,
    WorkItemBlocker,
    WorkItemInputArtifactBinding,
    WorkItemOutputArtifactBinding,
    WorkItemReview,
    WorkItemRun,
    _merge_input_bindings,
    _merge_output_bindings,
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


__all__ = [
    "TeamWorkItem",
]
