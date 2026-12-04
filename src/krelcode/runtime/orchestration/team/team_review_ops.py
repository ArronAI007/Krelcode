"""Findings, conflicts and their escalation."""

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

from .team_state_ops import TeamStateOpsMixin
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



class TeamReviewOpsMixin(TeamCoordinationHost):
        def add_finding(
            self,
            team_id: str,
            finding: TeamFinding,
        ) -> TeamState:
            state = self.store.mutate(
                team_id, lambda value: value.add_finding(finding))
            if finding.blocks_completion:
                topology = TeamTopology(state.manifest.topology)
                conflict_owner = (
                    state.manifest.arbitration_member_id
                    if topology is TeamTopology.PEER
                    else state.manifest.owner_member_id
                )
                conflict = TeamConflict(
                    conflict_id="",
                    statement=f"Blocking finding: {finding.claim}",
                    work_item_ids=(finding.work_item_id,),
                    finding_ids=(finding.finding_id,),
                    severity=finding.severity,
                    owner_member_id=conflict_owner,
                    escalation_target=(
                        state.manifest.final_approver
                        or state.manifest.arbitration_member_id
                    ),
                )
                def record_conflict_message(value: TeamState) -> TeamState:
                    item = value.work_item(finding.work_item_id)
                    return self._append_message(
                        value.add_conflict(conflict),
                        TeamMessage(
                            message_id="",
                            team_id=team_id,
                            sender_member_id=finding.author_member_id,
                            recipient_member_id=(
                                value.manifest.owner_member_id),
                            kind=TeamMessageKind.CONFLICT,
                            payload={
                                "event": "conflict",
                                "conflict_id": conflict.conflict_id,
                                "finding_ids": list(conflict.finding_ids),
                            },
                            work_item_id=finding.work_item_id,
                            state_ref=(
                                TeamStateOpsMixin._work_item_state_ref(item)
                                if item is not None else ""),
                            artifact_refs=(
                                tuple(binding.artifact_id
                                      for binding in item.current_outputs)
                                if item is not None else ()),
                            revision_ids=(
                                TeamStateOpsMixin._work_item_revision_ids(item)
                                if item is not None else ()),
                            visibility=TeamMessageVisibility.WORK_ITEM,
                            visible_member_ids=(
                                *self._work_item_participants(
                                    value, finding.work_item_id),
                                value.manifest.owner_member_id,
                            ),
                            deduplication_key=(
                                f"conflict:{conflict.conflict_id}"),
                            trace_context=TeamStateOpsMixin._item_trace_context(
                                item),
                        ),
                    )

                state = self.store.mutate(team_id, record_conflict_message)
            return state


        def add_conflict(
            self,
            team_id: str,
            conflict: TeamConflict,
        ) -> TeamState:
            state = self.state(team_id)
            if TeamTopology(state.manifest.topology) is TeamTopology.PEER:
                conflict = replace(
                    conflict,
                    owner_member_id=(
                        conflict.owner_member_id
                        or state.manifest.arbitration_member_id),
                    escalation_target=(
                        conflict.escalation_target
                        or state.manifest.arbitration_member_id
                        or state.manifest.final_approver),
                )
            def apply(value: TeamState) -> TeamState:
                work_item_id = (
                    conflict.work_item_ids[0]
                    if conflict.work_item_ids else "")
                item = value.work_item(work_item_id)
                return self._append_message(
                    value.add_conflict(conflict),
                    TeamMessage(
                        message_id="",
                        team_id=team_id,
                        sender_member_id=conflict.owner_member_id,
                        recipient_member_id=(
                            conflict.escalation_target
                            or value.manifest.owner_member_id),
                        kind=TeamMessageKind.CONFLICT,
                        payload={
                            "event": "conflict",
                            "conflict_id": conflict.conflict_id,
                            "finding_ids": list(conflict.finding_ids),
                        },
                        work_item_id=work_item_id,
                        state_ref=(
                            TeamStateOpsMixin._work_item_state_ref(item)
                            if item is not None else ""),
                        artifact_refs=(
                            tuple(binding.artifact_id
                                  for binding in item.current_outputs)
                            if item is not None else ()),
                        revision_ids=(
                            TeamStateOpsMixin._work_item_revision_ids(item)
                            if item is not None else ()),
                        visibility=TeamMessageVisibility.WORK_ITEM,
                        visible_member_ids=(
                            *self._work_item_participants(
                                value, work_item_id),
                            value.manifest.owner_member_id,
                            conflict.escalation_target,
                        ),
                        deduplication_key=f"conflict:{conflict.conflict_id}",
                        trace_context=TeamStateOpsMixin._item_trace_context(item),
                    ),
                )

            return self.store.mutate(team_id, apply)


        def resolve_finding(
            self,
            team_id: str,
            finding_id: str,
            resolution: str,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                findings = tuple(
                    item.resolve(resolution)
                    if item.finding_id == finding_id else item
                    for item in value.findings
                )
                return replace(
                    value, findings=findings, updated_at=time.time())

            return self.store.mutate(team_id, apply)


        def resolve_conflict(
            self,
            team_id: str,
            conflict_id: str,
            resolution: str,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                conflicts = tuple(
                    item.resolve(resolution)
                    if item.conflict_id == conflict_id else item
                    for item in value.conflicts
                )
                return replace(
                    value, conflicts=conflicts, updated_at=time.time())

            return self.store.mutate(team_id, apply)


        def escalate_conflict(
            self,
            team_id: str,
            conflict_id: str,
            target: str,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                conflicts: list[TeamConflict] = []
                target_conflict: TeamConflict | None = None
                for conflict_item in value.conflicts:
                    if conflict_item.conflict_id == conflict_id:
                        target_conflict = conflict_item.escalate(target)
                        conflicts.append(target_conflict)
                    else:
                        conflicts.append(conflict_item)
                updated = replace(
                    value, conflicts=tuple(conflicts), updated_at=time.time())
                if target_conflict is None:
                    return updated
                work_item_id = (
                    target_conflict.work_item_ids[0]
                    if target_conflict.work_item_ids else "")
                work_item = updated.work_item(work_item_id)
                return self._append_message(
                    updated,
                    TeamMessage(
                        message_id="",
                        team_id=team_id,
                        sender_member_id=value.manifest.owner_member_id,
                        recipient_member_id=target,
                        kind=TeamMessageKind.ESCALATION,
                        payload={
                            "event": "conflict_escalated",
                            "conflict_id": target_conflict.conflict_id,
                            "escalation_target": target,
                        },
                        work_item_id=work_item_id,
                        state_ref=(
                            TeamStateOpsMixin._work_item_state_ref(work_item)
                            if work_item is not None else ""),
                        artifact_refs=(
                            tuple(binding.artifact_id
                                  for binding in work_item.current_outputs)
                            if work_item is not None else ()),
                        revision_ids=(
                            TeamStateOpsMixin._work_item_revision_ids(work_item)
                            if work_item is not None else ()),
                        visibility=TeamMessageVisibility.WORK_ITEM,
                        visible_member_ids=(target,),
                        deduplication_key=(
                            f"escalation:{target_conflict.conflict_id}"),
                        trace_context=TeamStateOpsMixin._item_trace_context(work_item),
                    ),
                )

            return self.store.mutate(team_id, apply)


        def _escalate_no_member(
            self,
            state: TeamState,
            item: TeamWorkItem,
        ) -> None:
            conflict = TeamConflict(
                conflict_id="",
                statement=(
                    f"No eligible member for {item.work_item_id}: "
                    f"role={item.role}, capabilities="
                    f"{','.join(item.required_capabilities)}"),
                work_item_ids=(item.work_item_id,),
                severity=TeamFindingSeverity.HIGH,
                escalation_target=(
                    state.manifest.final_approver
                    or state.manifest.owner_member_id
                    or "human"),
            )
            updated_item = item.advance(
                status=TeamWorkItemStatus.ESCALATED)

            def apply(value: TeamState) -> TeamState:
                value = self._replace_item(value, updated_item)
                value = value.add_conflict(conflict)
                return self._append_message(
                    value,
                    TeamMessage(
                        message_id="",
                        team_id=value.manifest.team_id,
                        sender_member_id=value.manifest.owner_member_id,
                        recipient_member_id=conflict.escalation_target,
                        kind=TeamMessageKind.ESCALATION,
                        payload={
                            "event": "no_eligible_member",
                            "conflict_id": conflict.conflict_id,
                            "role": item.role,
                            "capabilities": list(item.required_capabilities),
                        },
                        work_item_id=item.work_item_id,
                        state_ref=TeamStateOpsMixin._work_item_state_ref(updated_item),
                        artifact_refs=tuple(
                            binding.artifact_id
                            for binding in updated_item.current_outputs),
                        revision_ids=TeamStateOpsMixin._work_item_revision_ids(updated_item),
                        visibility=TeamMessageVisibility.WORK_ITEM,
                        visible_member_ids=(
                            *item.assignment.participants,
                            conflict.escalation_target,
                        ),
                        deduplication_key=(
                            f"no-member:{item.work_item_id}"),
                        trace_context=TeamStateOpsMixin._item_trace_context(item),
                    ),
                )

            self.store.mutate(state.manifest.team_id, apply)
