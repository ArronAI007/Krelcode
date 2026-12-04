"""Deterministic routing over local, A2A and gateway route declarations."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from krelcode.contracts.remote_update import RemoteTaskUpdateMode
from krelcode.contracts.remote_agent import RemoteAgentDescriptor
from ....contracts.team import TeamMember, TeamWorkItem


class AgentRouteLike(Protocol):
    name: str
    agent_definition: str
    capability_tags: Sequence[str]
    health: object
    workspace_ids: Sequence[str]
    priority: int


@dataclass(frozen=True)
class TeamRoutingProposal:
    """Untrusted model suggestion; it can rank valid candidates only."""

    candidate_member_ids: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "candidate_member_ids",
            tuple(dict.fromkeys(
                value for item in self.candidate_member_ids
                if (value := str(item).strip()))),
        )
        object.__setattr__(
            self,
            "capabilities",
            tuple(dict.fromkeys(
                value for item in self.capabilities
                if (value := str(item).strip()))),
        )
        object.__setattr__(self, "reason", str(self.reason or "").strip())
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object] | None,
    ) -> "TeamRoutingProposal | None":
        value = raw if isinstance(raw, Mapping) else {}
        raw_ids = value.get("candidate_member_ids")
        raw_caps = value.get("capabilities")
        raw_metadata = value.get("metadata")
        if not raw_ids and not raw_caps:
            return None
        return cls(
            candidate_member_ids=tuple(
                str(item) for item in (
                    raw_ids if isinstance(raw_ids, (list, tuple)) else ())),
            capabilities=tuple(
                str(item) for item in (
                    raw_caps if isinstance(raw_caps, (list, tuple)) else ())),
            reason=str(value.get("reason") or ""),
            metadata=(
                raw_metadata
                if isinstance(raw_metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class TeamRoutingCandidate:
    member_id: str
    source_kinds: tuple[str, ...]
    capabilities: tuple[str, ...]
    health: str = "healthy"
    tenant_scope: str = ""
    trust_domain: str = ""
    update_modes: tuple[str, ...] = ("polling",)
    priority: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "member_id", str(self.member_id or "").strip())
        if not self.member_id:
            raise ValueError("TeamRoutingCandidate.member_id 不能为空")
        object.__setattr__(
            self, "source_kinds", _strings(self.source_kinds))
        object.__setattr__(
            self, "capabilities", _strings(self.capabilities))
        for name in ("health", "tenant_scope", "trust_domain"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "update_modes", _strings(self.update_modes))
        object.__setattr__(self, "priority", int(self.priority))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "member_id": self.member_id,
            "source_kinds": list(self.source_kinds),
            "capabilities": list(self.capabilities),
            "health": self.health,
            "tenant_scope": self.tenant_scope,
            "trust_domain": self.trust_domain,
            "update_modes": list(self.update_modes),
            "priority": self.priority,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TeamRoutingDecision:
    selected_member_id: str
    candidate_member_ids: tuple[str, ...]
    rejected: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    proposal_member_ids: tuple[str, ...] = ()
    proposal_applied: bool = False
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "selected_member_id",
            str(self.selected_member_id or "").strip())
        object.__setattr__(
            self, "candidate_member_ids",
            _strings(self.candidate_member_ids))
        object.__setattr__(
            self,
            "rejected",
            MappingProxyType({
                str(key): _strings(value)
                for key, value in self.rejected.items()
            }),
        )
        object.__setattr__(
            self, "proposal_member_ids",
            _strings(self.proposal_member_ids))
        object.__setattr__(self, "proposal_applied", bool(self.proposal_applied))
        object.__setattr__(self, "reasons", _strings(self.reasons))

    def to_dict(self) -> dict[str, object]:
        return {
            "selected_member_id": self.selected_member_id,
            "candidate_member_ids": list(self.candidate_member_ids),
            "rejected": {
                key: list(value) for key, value in self.rejected.items()
            },
            "proposal_member_ids": list(self.proposal_member_ids),
            "proposal_applied": self.proposal_applied,
            "reasons": list(self.reasons),
        }


class TeamDynamicRouter:
    """Merge declarations, then apply deterministic eligibility and ordering."""

    def __init__(
        self,
        *,
        descriptors: Mapping[str, RemoteAgentDescriptor] | None = None,
        routes: Mapping[str, AgentRouteLike] | None = None,
    ) -> None:
        self.descriptors = dict(descriptors or {})
        self.routes = dict(routes or {})

    def select(
        self,
        members: Sequence[TeamMember],
        work_item: TeamWorkItem,
        *,
        proposal: TeamRoutingProposal | None = None,
        tenant_id: str = "",
        workspace_id: str = "",
    ) -> TeamRoutingDecision:
        proposal = proposal or TeamRoutingProposal()
        candidates = self._candidates(members)
        rejected: dict[str, tuple[str, ...]] = {}
        eligible: list[TeamRoutingCandidate] = []
        for candidate in candidates.values():
            reasons: list[str] = []
            if not set(work_item.required_capabilities).issubset(
                set(candidate.capabilities)
            ):
                reasons.append("capability_mismatch")
            if candidate.health not in {"healthy", "degraded"}:
                reasons.append(f"health_unavailable:{candidate.health}")
            if (
                tenant_id
                and candidate.tenant_scope
                and candidate.tenant_scope != tenant_id
            ):
                reasons.append("tenant_scope_mismatch")
            route = self.routes.get(candidate.member_id)
            if route is not None:
                if (
                    workspace_id
                    and route.workspace_ids
                    and workspace_id not in route.workspace_ids
                ):
                    reasons.append("workspace_affinity_mismatch")
                if not set(work_item.required_capabilities).issubset(
                    set(route.capability_tags)
                ):
                    reasons.append("route_capability_mismatch")
            descriptor = self.descriptors.get(candidate.member_id)
            if descriptor is not None:
                trust = descriptor.trust_evidence
                if trust is not None and not trust.valid_at():
                    reasons.append("agent_card_trust_invalid")
                if not descriptor.healthy:
                    reasons.append("agent_card_unhealthy")
            if reasons:
                rejected[candidate.member_id] = tuple(dict.fromkeys(reasons))
            else:
                eligible.append(candidate)
        if not eligible:
            return TeamRoutingDecision(
                selected_member_id="",
                candidate_member_ids=tuple(
                    item.member_id for item in candidates.values()),
                rejected=rejected,
                proposal_member_ids=proposal.candidate_member_ids,
                reasons=("no_eligible_candidate",),
            )
        proposed = set(proposal.candidate_member_ids)
        invalid_proposals = proposed - {
            item.member_id for item in eligible}
        eligible.sort(key=lambda item: (
            0 if item.member_id in proposed else 1,
            -item.priority,
            item.member_id,
        ))
        selected = eligible[0]
        reasons = ["deterministic_candidate_selected"]
        if selected.member_id in proposed:
            reasons.append("model_proposal_ranked_valid_candidate")
        if invalid_proposals:
            reasons.append("invalid_proposals_rejected")
        return TeamRoutingDecision(
            selected_member_id=selected.member_id,
            candidate_member_ids=tuple(item.member_id for item in eligible),
            rejected=rejected,
            proposal_member_ids=proposal.candidate_member_ids,
            proposal_applied=selected.member_id in proposed,
            reasons=tuple(reasons),
        )

    def _candidates(
        self,
        members: Sequence[TeamMember],
    ) -> dict[str, TeamRoutingCandidate]:
        candidates: dict[str, TeamRoutingCandidate] = {}
        for member in members:
            route = self.routes.get(member.agent_id)
            descriptor = self.descriptors.get(member.agent_id)
            source_kinds = ["team_member"]
            capabilities = set(member.capabilities)
            health = "healthy"
            tenant_scope = ""
            trust_domain = ""
            update_modes: tuple[str, ...] = ("polling",)
            priority = 0
            if route is not None:
                source_kinds.append("agent_route")
                capabilities.update(route.capability_tags)
                health = str(getattr(route.health, "value", route.health))
                priority = max(priority, int(route.priority))
            if descriptor is not None:
                source_kinds.append("a2a_agent_card")
                capabilities.update(descriptor.capabilities)
                health = (
                    "healthy" if descriptor.healthy else "unavailable")
                tenant_scope = descriptor.tenant_scope
                trust = descriptor.trust_evidence
                trust_domain = trust.trust_domain if trust is not None else ""
                update_modes = tuple(
                    RemoteTaskUpdateMode(item).value
                    for item in descriptor.update_modes)
            candidates[member.agent_id] = TeamRoutingCandidate(
                member_id=member.agent_id,
                source_kinds=tuple(source_kinds),
                capabilities=tuple(capabilities),
                health=health,
                tenant_scope=tenant_scope,
                trust_domain=trust_domain,
                update_modes=update_modes,
                priority=priority,
            )
        return candidates


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


__all__ = [
    "AgentRouteLike",
    "TeamDynamicRouter",
    "TeamRoutingCandidate",
    "TeamRoutingDecision",
    "TeamRoutingProposal",
]
