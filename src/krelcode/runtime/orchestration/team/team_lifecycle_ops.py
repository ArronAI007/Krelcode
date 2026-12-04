"""Team completion, acceptance, revision and stop decisions."""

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



class TeamLifecycleOpsMixin(TeamCoordinationHost):
        def completion(
            self,
            team_id: str,
        ) -> TeamCompletionProjection:
            state = self.state(team_id)
            pending = tuple(
                item.work_item_id for item in state.work_items
                if item.status is not TeamWorkItemStatus.COMPLETED
            )
            conflicts = tuple(
                item.conflict_id for item in state.open_conflicts)
            findings = tuple(
                item.finding_id for item in state.blocking_findings)
            review_blockers: list[str] = []
            for item in state.work_items:
                latest: dict[
                    tuple[str, str], WorkItemReview
                ] = {}
                for review in item.reviews:
                    latest[(review.reviewer_member_id, review.role_id)] = review
                for role_id in item.assignment.required_review_roles:
                    accepted = any(
                        review.role_id == role_id
                        and review.decision is TeamReviewDecision.ACCEPTED
                        for review in latest.values()
                    )
                    if not accepted:
                        review_blockers.append(
                            f"review_required:{item.work_item_id}:{role_id}")
                decision_owner = item.assignment.decision_owner
                if decision_owner and not any(
                    review.reviewer_member_id == decision_owner
                    and review.decision is TeamReviewDecision.ACCEPTED
                    for review in latest.values()
                ):
                    review_blockers.append(
                        f"decision_owner_acceptance_missing:"
                        f"{item.work_item_id}")
            requires_acceptance = bool(
                state.manifest.final_approver
                or state.manifest.acceptance_criteria
                or state.manifest.required_evidence
            )
            blockers: list[str] = []
            if pending:
                blockers.append("work_items_incomplete")
            blockers.extend(
                f"work_item_blocked:{item.blocker_id}"
                for item in state.open_work_item_blockers)
            if conflicts:
                blockers.append("open_conflicts")
            if findings:
                blockers.append("blocking_findings")
            blockers.extend(review_blockers)
            if TeamTopology(state.manifest.topology) is TeamTopology.HIERARCHICAL:
                for subteam_id in state.manifest.subteam_ids:
                    child = self.store.get(subteam_id)
                    if child is None:
                        blockers.append(f"subteam_missing:{subteam_id}")
                    elif child.status not in {
                        TeamStatus.ACCEPTED,
                        TeamStatus.ARCHIVED,
                    }:
                        blockers.append(f"subteam_incomplete:{subteam_id}")
                    elif (
                        child.status is TeamStatus.ACCEPTED
                        and not child.accepted_by
                    ):
                        blockers.append(
                            f"subteam_acceptance_missing:{subteam_id}")
            if state.stop_decision.should_stop:
                blockers.append(
                    "team_stop_policy:"
                    + ",".join(state.stop_decision.reasons))
            if requires_acceptance and not state.accepted_by:
                blockers.append("team_acceptance_missing")
            return TeamCompletionProjection(
                team_id=team_id,
                can_complete=not blockers,
                blockers=tuple(blockers),
                pending_work_item_ids=pending,
                open_conflict_ids=conflicts,
                blocking_finding_ids=findings,
                requires_acceptance=requires_acceptance,
                accepted_by=state.accepted_by,
            )


        def accept_team(
            self,
            team_id: str,
            *,
            actor_id: str,
            evidence_refs: Sequence[str],
        ) -> TeamState:
            state = self.state(team_id)
            if state.status is TeamStatus.ACCEPTED:
                return state
            if state.status in {
                TeamStatus.REJECTED_FOR_REVISION,
                TeamStatus.ARCHIVED,
                TeamStatus.FAILED,
                TeamStatus.NEEDS_USER,
            }:
                raise ValueError(
                    f"Team 状态不允许验收: {TeamStatus(state.status).value}")
            authorized = (
                state.manifest.final_approver
                or state.manifest.owner_member_id)
            if actor_id != authorized:
                raise PermissionError(
                    f"{actor_id} 无权验收 Team {team_id}")
            projection = self.completion(team_id)
            blockers = tuple(
                item for item in projection.blockers
                if item != "team_acceptance_missing")
            if blockers:
                raise ValueError(
                    "Team 尚未达到验收条件: " + ", ".join(blockers))
            return self.store.mutate(
                team_id,
                lambda value: replace(
                    value,
                    status=TeamStatus.ACCEPTED,
                    accepted_by=actor_id,
                    accepted_at=time.time(),
                    acceptance_evidence=tuple(evidence_refs),
                    updated_at=time.time(),
                ),
            )


        def reject_team_for_revision(
            self,
            team_id: str,
            *,
            actor_id: str,
            reason: str,
        ) -> TeamState:
            state = self.state(team_id)
            if state.status in {
                TeamStatus.ARCHIVED,
                TeamStatus.FAILED,
                TeamStatus.NEEDS_USER,
            }:
                raise ValueError(
                    f"Team 状态不允许修订: {TeamStatus(state.status).value}")
            authorized = (
                state.manifest.final_approver
                or state.manifest.owner_member_id)
            if actor_id != authorized:
                raise PermissionError(
                    f"{actor_id} 无权要求 Team {team_id} 修订")
            return self.store.mutate(
                team_id,
                lambda value: replace(
                    value,
                    status=TeamStatus.REJECTED_FOR_REVISION,
                    accepted_by="",
                    accepted_at=0.0,
                    acceptance_evidence=(),
                    updated_at=time.time(),
                ),
            )


        def archive_team(
            self,
            team_id: str,
            *,
            actor_id: str,
        ) -> TeamState:
            state = self.state(team_id)
            if state.status is not TeamStatus.ACCEPTED:
                raise ValueError("只有 accepted Team 可以归档")
            authorized = (
                state.manifest.final_approver
                or state.manifest.owner_member_id)
            if actor_id != authorized:
                raise PermissionError(
                    f"{actor_id} 无权归档 Team {team_id}")
            return self.store.mutate(
                team_id,
                lambda value: replace(
                    value,
                    status=TeamStatus.ARCHIVED,
                    updated_at=time.time(),
                ),
            )


        def apply_revision(
            self,
            team_id: str,
            revision: TeamRevision,
        ) -> TeamState:
            state = self.state(team_id)
            all_ids = tuple(item.work_item_id for item in state.work_items)
            affected = tuple(
                revision.affected_work_item_ids or all_ids)
            unknown = set(affected) - set(all_ids)
            if unknown:
                raise ValueError(f"Revision 引用未知 WorkItem: {unknown}")
            affected_ids = set(affected)
            preserved = tuple(
                work_item_id for work_item_id in all_ids
                if work_item_id not in affected_ids)
            run_reason = (
                WorkItemRunReason.PLAN_CHANGE
                if revision.kind is TeamRevisionKind.PLAN
                else WorkItemRunReason.REQUIREMENT_CHANGE
            )
            work_items: list[TeamWorkItem] = []
            for item in state.work_items:
                if item.work_item_id not in affected_ids:
                    work_items.append(item)
                    continue
                stale_outputs = tuple(
                    replace(binding, current=False)
                    for binding in item.output_bindings
                )
                runs: list[WorkItemRun] = []
                for run in item.runs:
                    if run.status in {
                        WorkItemRunStatus.RUNNING,
                        WorkItemRunStatus.WAITING,
                    }:
                        runs.append(run.supersede(
                            f"revision: {revision.revision_id}"))
                    else:
                        runs.append(run)
                if revision.kind is TeamRevisionKind.PLAN:
                    updated = item.advance(
                        status=TeamWorkItemStatus.READY,
                        runtime_task_id="",
                        result_ref="",
                        next_run_reason=run_reason,
                        next_run_reason_detail=revision.summary,
                        plan_revision_id=revision.revision_id,
                    )
                else:
                    updated = item.advance(
                        status=TeamWorkItemStatus.READY,
                        runtime_task_id="",
                        result_ref="",
                        next_run_reason=run_reason,
                        next_run_reason_detail=revision.summary,
                        requirement_revision_id=revision.revision_id,
                        requirement_digest=revision.digest,
                    )
                work_items.append(replace(
                    updated,
                    output_bindings=stale_outputs,
                    runs=tuple(runs),
                ))
            resolved_revision = replace(
                revision,
                affected_work_item_ids=affected,
                preserved_work_item_ids=preserved,
            )

            def apply(value: TeamState) -> TeamState:
                if any(
                    item.revision_id == revision.revision_id
                    for item in value.revisions
                ):
                    raise ValueError(
                        f"Revision 已存在: {revision.revision_id}")
                return replace(
                    value,
                    work_items=tuple(work_items),
                    revisions=(*value.revisions, resolved_revision),
                    status=TeamStatus.ACTIVE,
                    plan_revision_id=(
                        revision.revision_id
                        if revision.kind is TeamRevisionKind.PLAN
                        else value.plan_revision_id),
                    requirement_revision_id=(
                        revision.revision_id
                        if revision.kind is TeamRevisionKind.REQUIREMENT
                        else value.requirement_revision_id),
                    requirement_digest=(
                        revision.digest
                        if revision.kind is TeamRevisionKind.REQUIREMENT
                        else value.requirement_digest),
                    updated_at=time.time(),
                )

            return self.store.mutate(team_id, apply)


        def apply_plan_revision(
            self,
            team_id: str,
            *,
            revision_id: str,
            summary: str,
            affected_work_item_ids: Sequence[str],
            actor_member_id: str = "",
            parent_revision_id: str = "",
        ) -> TeamState:
            return self.apply_revision(team_id, TeamRevision(
                revision_id=revision_id,
                parent_revision_id=parent_revision_id,
                kind=TeamRevisionKind.PLAN,
                summary=summary,
                affected_work_item_ids=tuple(affected_work_item_ids),
                actor_member_id=actor_member_id,
            ))


        def apply_plan_control_revision(
            self,
            team_id: str,
            revision: PlanRevision,
            *,
            affected_work_item_ids: Sequence[str],
            actor_member_id: str = "",
        ) -> TeamState:
            return self.apply_revision(team_id, TeamRevision(
                revision_id=revision.revision_id,
                parent_revision_id=revision.parent_revision_id,
                kind=TeamRevisionKind.PLAN,
                summary=revision.trigger_fact or "plan revision",
                affected_work_item_ids=tuple(affected_work_item_ids),
                actor_member_id=actor_member_id,
                metadata={
                    "trigger_observation_id": revision.trigger_observation_id,
                    "preserved_completed_ids": list(
                        revision.preserved_completed_ids),
                    "added_ids": list(revision.added_ids),
                    "removed_ids": list(revision.removed_ids),
                    "modified_ids": list(revision.modified_ids),
                },
            ))


        def apply_requirement_revision(
            self,
            team_id: str,
            *,
            revision_id: str,
            digest: str,
            summary: str,
            affected_work_item_ids: Sequence[str],
            actor_member_id: str = "",
            parent_revision_id: str = "",
        ) -> TeamState:
            return self.apply_revision(team_id, TeamRevision(
                revision_id=revision_id,
                parent_revision_id=parent_revision_id,
                kind=TeamRevisionKind.REQUIREMENT,
                summary=summary,
                affected_work_item_ids=tuple(affected_work_item_ids),
                actor_member_id=actor_member_id,
                digest=digest,
            ))


        def stop_decision(
            self,
            team_id: str,
            *,
            additional_work_items: int = 0,
            additional_runs: int = 1,
            now: float | None = None,
        ) -> TeamStopDecision:
            state = self.state(team_id)
            return self._evaluate_stop(
                state,
                additional_work_items=additional_work_items,
                additional_runs=additional_runs,
                now=now,
            )
