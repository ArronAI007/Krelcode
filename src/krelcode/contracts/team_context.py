"""Bounded team context projections for a member turn."""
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
    TeamStatus,
    TeamTopology,
    TeamWorkItemStatus,
    WorkItemBlockerStatus,
)
from .team_handoff import TeamHandoff
from .team_work import (
    WorkItemBlocker,
    WorkItemInputArtifactBinding,
    WorkItemOutputArtifactBinding,
)
from .team_state import (
    TeamState,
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
    "TeamCompletionProjection",
    "TeamContextDependency",
    "TeamContextOmission",
    "TeamContextView",
]
