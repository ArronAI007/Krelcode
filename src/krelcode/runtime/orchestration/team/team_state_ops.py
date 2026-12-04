"""Shared state access and small projection helpers."""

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

from .team_ports import (
    TeamCoordinationHost,
    MemberPreflightResult,
    NoEligibleTeamMember,
    TeamArtifactPublisherPort,
    TeamMemberAdapterRegistryPort,
    TeamMessageTransportPort,
    TeamRuntimeSubmission,
    TeamSubmissionFactoryPort,
)



class TeamStateOpsMixin(TeamCoordinationHost):
        def state(self, team_id: str) -> TeamState:
            state = self.store.get(team_id)
            if state is None:
                raise KeyError(f"未知 Team: {team_id}")
            return state


        def topology(self, team_id: str) -> TeamTopology:
            return TeamTopology(self.state(team_id).manifest.topology)


        @staticmethod
        def _work_item_participants(
            state: TeamState,
            work_item_id: str,
        ) -> tuple[str, ...]:
            item = state.work_item(work_item_id)
            return item.assignment.participants if item is not None else ()


        @staticmethod
        def _replace_item(
            state: TeamState,
            item: TeamWorkItem,
        ) -> TeamState:
            return state.replace_work_item(item)


        @staticmethod
        def _item_trace_context(
            item: TeamWorkItem | None,
        ) -> TeamTraceContext | None:
            run = item.run() if item is not None else None
            return run.trace_context if run is not None else None


        @staticmethod
        def _work_item_state_ref(item: TeamWorkItem) -> str:
            return (
                f"team-state:work-item:{item.work_item_id}@{item.state_digest}")


        @staticmethod
        def _work_item_revision_ids(
            item: TeamWorkItem,
        ) -> tuple[str, ...]:
            return tuple(value for value in (
                item.plan_revision_id,
                item.requirement_revision_id,
            ) if value)


        def _manifest_delegation_depth(self, manifest: TeamManifest) -> int:
            depth = 1
            parent_id = manifest.parent_team_id
            visited: set[str] = set()
            while parent_id and parent_id not in visited:
                visited.add(parent_id)
                parent = self.store.get(parent_id)
                if parent is None:
                    break
                depth += 1
                parent_id = parent.manifest.parent_team_id
            return depth
