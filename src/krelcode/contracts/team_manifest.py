"""Team manifest and topology decision contracts."""
from __future__ import annotations
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Mapping, Sequence
from .team_governance import (
    TeamObservabilityPolicy,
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
    TeamTopology,
)
from .team_lifecycle import (
    TeamStopPolicy,
)
from .team_membership import (
    TeamMember,
    TeamRoleDefinition,
)
from .team_work_item import (
    TeamWorkItem,
)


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


__all__ = [
    "TeamManifest",
    "TeamTopologyDecision",
    "TopologySelectionContext",
]
