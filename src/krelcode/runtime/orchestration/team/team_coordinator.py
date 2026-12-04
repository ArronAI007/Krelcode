"""Deterministic durable coordination for Agent teams."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence

from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskHandle, RuntimeTaskRuntimePort
from ....contracts.communication import (
    CommunicationContract,
    CommunicationNegotiation,
    TransportDisposition,
)
from krelcode.contracts.communication_derivation import negotiate_communication_contract
from ....contracts.team_governance import (
    TeamSpanLink,
    TeamTraceContext,
)
from krelcode.contracts.plan import PlanRevision
from ....contracts.delegation_primitives import DelegationKnownContext
from ....contracts.team_store import TeamStorePort
from ....contracts.team import (
    TeamCompletionProjection,
    TeamConflict,
    TeamConflictStatus,
    TeamContextView,
    TeamFinding,
    TeamFindingSeverity,
    TeamFindingStatus,
    TeamHandoff,
    TeamManifest,
    TeamMember,
    MemberAdapterManifest,
    MemberAdapterProbe,
    MemberAvailability,
    TeamArtifactDelivery,
    TeamMessage,
    TeamMessageTransportReceipt,
    TeamMessageKind,
    TeamState,
    TeamStatus,
    TeamMemberRuntimeBinding,
    TeamTopology,
    TeamInterface,
    TeamMembershipRevision,
    TeamMembershipStatus,
    TeamWorkItem,
    TeamWorkItemStatus,
    TeamMessageVisibility,
    TeamReviewDecision,
    TeamRevision,
    TeamRevisionKind,
    TeamRoleDefinition,
    TeamStopAction,
    TeamStopDecision,
    WorkItemAssignment,
    WorkItemBlocker,
    WorkItemBlockerKind,
    WorkItemBlockerStatus,
    WorkItemInputArtifactBinding,
    WorkItemOutputArtifactBinding,
    WorkItemReview,
    WorkItemRun,
    WorkItemRunReason,
    WorkItemRunStatus,
    TopologySelectionContext,
)
from .team_routing import (
    TeamDynamicRouter,
    TeamRoutingDecision,
    TeamRoutingProposal,
)
from .team_topology import TeamTopologyPolicy
from .team_authority import (
    build_authority_snapshot,
    intersect_authority,
)
from .team_metrics import TeamMetricsReport, build_team_metrics

from .team_dispatch_ops import TeamDispatchOpsMixin
from .team_lifecycle_ops import TeamLifecycleOpsMixin
from .team_membership_ops import TeamMembershipOpsMixin
from .team_message_ops import TeamMessageOpsMixin
from .team_observation_ops import TeamObservationOpsMixin
from .team_ports import (
    MemberPreflightResult,
    NoEligibleTeamMember,
    TeamArtifactPublisherPort,
    TeamMemberAdapterRegistryPort,
    TeamMessageTransportPort,
    TeamRuntimeSubmission,
    TeamSubmissionFactoryPort,
)
from .team_reassign_ops import TeamReassignOpsMixin
from .team_review_ops import TeamReviewOpsMixin
from .team_state_ops import TeamStateOpsMixin
from .team_submission import TemplateTeamSubmissionFactory
from .team_sync_ops import TeamSyncOpsMixin
from .team_work_ops import TeamWorkOpsMixin

from .team_observability import (
    TeamObservationProjector,
    TeamObservabilityRecord,
)

class TeamCoordinator(
    TeamStateOpsMixin,
    TeamMembershipOpsMixin,
    TeamWorkOpsMixin,
    TeamDispatchOpsMixin,
    TeamSyncOpsMixin,
    TeamReassignOpsMixin,
    TeamReviewOpsMixin,
    TeamLifecycleOpsMixin,
    TeamMessageOpsMixin,
    TeamObservationOpsMixin,
):
    """Assign, recover, reassign and accept durable team work.

    Coordination is composed from one mixin per responsibility axis so each axis
    stays reviewable on its own: state access, membership, work-item operations,
    dispatch, reconciliation, reassignment, findings, lifecycle, messaging and
    observation.
    """

    def __init__(
        self,
        store: TeamStorePort,
        runtime: RuntimeTaskRuntimePort,
        submission_factory: TeamSubmissionFactoryPort,
        *,
        adapter_registry: TeamMemberAdapterRegistryPort | None = None,
        binding_stale_after_seconds: float = 300.0,
        topology_policy: TeamTopologyPolicy | None = None,
        dynamic_router: TeamDynamicRouter | None = None,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.submission_factory = submission_factory
        self.adapter_registry = adapter_registry
        self.binding_stale_after_seconds = max(
            1.0, float(binding_stale_after_seconds))
        self.topology_policy = topology_policy or TeamTopologyPolicy()
        self.dynamic_router = dynamic_router

    def create_team(
        self,
        manifest: TeamManifest,
        work_items: Sequence[TeamWorkItem],
        *,
        topology_context: TopologySelectionContext | None = None,
    ) -> TeamState:
        existing = self.store.get(manifest.team_id)
        if existing is not None:
            if existing.manifest.digest != manifest.digest:
                raise ValueError("TeamManifest 已存在且内容不同")
            return existing
        context = topology_context or TopologySelectionContext.from_work_items(
            work_items,
            stable_subteam_count=len(manifest.subteam_ids),
            independent_acceptance_boundaries=(
                len(manifest.subteam_ids)
                if len(manifest.subteam_ids) >= 2 else 0),
            arbitration_available=bool(
                manifest.arbitration_member_id
                or manifest.final_approver),
        )
        decision = self.topology_policy.select(context)
        manifest = replace(
            manifest,
            topology=decision.topology,
            metadata={
                **dict(manifest.metadata),
                "topology_decision": decision.to_dict(),
            },
        )
        topology_errors = self.topology_policy.validate(manifest, decision)
        if topology_errors:
            raise ValueError(
                "Team topology 不可用: " + ", ".join(topology_errors))
        policy = manifest.stop_policy
        if policy.max_work_items and len(work_items) > policy.max_work_items:
            raise ValueError(
                "TeamStopPolicy.max_work_items 超出: "
                f"{len(work_items)} > {policy.max_work_items}")
        if manifest.parent_team_id:
            parent = self.store.get(manifest.parent_team_id)
            if parent is None:
                raise ValueError("Hierarchical parent Team 不存在")
            if manifest.team_id not in parent.manifest.subteam_ids:
                raise ValueError("Parent Team 未声明该 subteam_id")
            if TeamTopology(parent.manifest.topology) is not (
                TeamTopology.HIERARCHICAL
            ):
                raise ValueError("Parent Team 不是 hierarchical topology")
        depth = self._manifest_delegation_depth(manifest)
        if policy.max_delegation_depth and depth > policy.max_delegation_depth:
            raise ValueError(
                "TeamStopPolicy.max_delegation_depth 超出: "
                f"{depth} > {policy.max_delegation_depth}")
        state = TeamState(
            manifest=manifest,
            work_items=tuple(work_items),
            membership_revisions=tuple(
                TeamMembershipRevision(
                    revision_id="",
                    team_id=manifest.team_id,
                    member_id=member.agent_id,
                    role_ids=member.all_role_ids,
                    status=TeamMembershipStatus.ACTIVE,
                    actor_id=manifest.owner_member_id,
                    reason="initial membership",
                )
                for member in manifest.members
            ),
            status=TeamStatus.ACTIVE,
        )
        for item in state.work_items:
            if item.owner_member_id and not manifest.member(
                item.owner_member_id
            ):
                raise ValueError(
                    f"WorkItem owner 不在团队中: {item.owner_member_id}")
        return self.store.put(state)

__all__ = [
    "MemberPreflightResult",
    "NoEligibleTeamMember",
    "TeamArtifactPublisherPort",
    "TeamCoordinator",
    "TeamMemberAdapterRegistryPort",
    "TeamMessageTransportPort",
    "TeamRuntimeSubmission",
    "TeamSubmissionFactoryPort",
    "TemplateTeamSubmissionFactory",
]
