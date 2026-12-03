"""Durable work handoff between members.

A handoff is the typed record of what one member delivers to the next: input
artifact bindings, accepted outputs, notes and the source/destination identity.
It is separate from the work item aggregate so that either side can evolve
without redefining the other.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from typing import Mapping, Sequence
from uuid import uuid4

from .delegation_primitives import DelegationKnownContext
from .team_governance import (
    AuthorityBoundaryRef,
    AuthorityIntersection,
    TeamTraceContext,
    WorkItemAuthoritySnapshot,
)
from .team_primitives import _mapping, _strings
from .team_work import (
    WorkItemInputArtifactBinding,
    WorkItemOutputArtifactBinding,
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


__all__ = ["TeamHandoff"]
