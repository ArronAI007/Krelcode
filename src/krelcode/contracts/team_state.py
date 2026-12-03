"""The durable team state aggregate."""
from __future__ import annotations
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
    _strings,
)
from .team_enums import (
    TeamConflictStatus,
    TeamStatus,
    TeamWorkItemStatus,
)
from .team_work import (
    WorkItemBlocker,
)
from .team_lifecycle import (
    TeamConflict,
    TeamFinding,
    TeamRevision,
    TeamStopDecision,
)
from .team_message import (
    TeamMessage,
)
from .team_membership import (
    MemberAdapterManifest,
    MemberAdapterProbe,
    TeamArtifactDelivery,
    TeamInterface,
    TeamMemberRuntimeBinding,
    TeamMembershipRevision,
)
from .team_work_item import (
    TeamWorkItem,
)
from .team_manifest import (
    TeamManifest,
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


__all__ = [
    "TeamState",
]
