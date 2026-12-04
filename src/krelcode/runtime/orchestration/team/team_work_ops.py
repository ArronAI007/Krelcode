"""Work-item level operations: blockers, reviews, interfaces, artifacts and cost."""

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



class TeamWorkOpsMixin(TeamCoordinationHost):
        def add_blocker(
            self,
            team_id: str,
            blocker: WorkItemBlocker,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                item = value.work_item(blocker.work_item_id)
                if item is None:
                    raise KeyError(blocker.work_item_id)
                run = item.run()
                blocker_ids = tuple(dict.fromkeys((
                    *(run.blocker_ids if run is not None else ()),
                    blocker.blocker_id,
                )))
                updated_run = (
                    run.suspend(blocker_ids=blocker_ids)
                    if run is not None else None)
                updated = item.advance(
                    status=TeamWorkItemStatus.WAITING,
                    blocker=blocker,
                    run=updated_run,
                )
                value = self._replace_item(value, updated)
                return replace(
                    value,
                    status=TeamStatus.WAITING,
                    updated_at=time.time(),
                )

            return self.store.mutate(team_id, apply)


        def resolve_blocker(
            self,
            team_id: str,
            blocker_id: str,
            *,
            evidence_refs: Sequence[str] = (),
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                for item in value.work_items:
                    blocker = next((
                        current for current in item.blockers
                        if current.blocker_id == blocker_id
                    ), None)
                    if blocker is None:
                        continue
                    resolved = replace(
                        blocker.resolve(),
                        evidence_refs=tuple(dict.fromkeys((
                            *blocker.evidence_refs,
                            *evidence_refs,
                        ))),
                    )
                    blockers = tuple(
                        resolved
                        if current.blocker_id == blocker_id else current
                        for current in item.blockers
                    )
                    still_open = tuple(
                        current for current in blockers
                        if current.status is WorkItemBlockerStatus.OPEN
                    )
                    run = item.run()
                    runs = list(item.runs)
                    if run is not None and run.status not in {
                        WorkItemRunStatus.COMPLETED,
                        WorkItemRunStatus.FAILED,
                        WorkItemRunStatus.CANCELLED,
                    }:
                        superseded = run.supersede(
                            f"blocker resolved: {blocker_id}")
                        runs = [
                            superseded if current.run_id == run.run_id else current
                            for current in runs
                        ]
                    updated = replace(
                        item,
                        blockers=blockers,
                        runs=tuple(runs),
                        status=(
                            item.status if still_open
                            else TeamWorkItemStatus.READY),
                        runtime_task_id=(
                            item.runtime_task_id if still_open else ""),
                        next_run_reason=(
                            item.next_run_reason if still_open
                            else WorkItemRunReason.RECOVERY),
                        next_run_reason_detail=(
                            item.next_run_reason_detail if still_open
                            else f"blocker resolved: {blocker_id}"),
                        updated_at=time.time(),
                    )
                    value = self._replace_item(value, updated)
                    return replace(
                        value,
                        status=(
                            TeamStatus.WAITING if still_open
                            else TeamStatus.ACTIVE),
                        updated_at=time.time(),
                    )
                raise KeyError(blocker_id)

            return self.store.mutate(team_id, apply)


        def retry_work_item(
            self,
            team_id: str,
            work_item_id: str,
            *,
            reason: str = "",
        ) -> TeamState:
            return self._prepare_existing_work_item(
                team_id,
                work_item_id,
                run_reason=WorkItemRunReason.RETRY,
                reason=reason or "runtime retry",
            )


        def request_rework(
            self,
            team_id: str,
            work_item_id: str,
            *,
            reason: str,
        ) -> TeamState:
            return self._prepare_existing_work_item(
                team_id,
                work_item_id,
                run_reason=WorkItemRunReason.REWORK,
                reason=reason,
            )


        def record_review(
            self,
            team_id: str,
            review: WorkItemReview,
        ) -> TeamState:
            state = self.state(team_id)
            item = state.work_item(review.work_item_id)
            member = state.manifest.member(review.reviewer_member_id)
            if item is None or member is None:
                raise KeyError(
                    f"{review.work_item_id}/{review.reviewer_member_id}")
            if (
                item.assignment.reviewer_member_ids
                and member.agent_id not in item.assignment.reviewer_member_ids
                and member.agent_id != item.assignment.decision_owner
            ):
                raise PermissionError(
                    f"{member.agent_id} 不是该 WorkItem 的 reviewer")
            if item.assignment.required_review_roles and not review.role_id:
                raise ValueError("required review 必须指定审核角色")
            if (
                review.role_id
                and review.role_id not in member.all_role_ids
            ):
                raise PermissionError(
                    f"{member.agent_id} 没有审核角色 {review.role_id}")
            role = state.manifest.role_definition(review.role_id)
            if role is not None and not role.can_review:
                raise PermissionError(
                    f"角色 {review.role_id} 没有审核权限")
            changes_requested = review.decision in {
                TeamReviewDecision.CHANGES_REQUESTED,
                TeamReviewDecision.REJECTED,
            }
            updated = item.advance(
                status=(
                    TeamWorkItemStatus.READY
                    if changes_requested else item.status
                ),
                runtime_task_id="" if changes_requested else None,
                review=review,
                next_run_reason=(
                    WorkItemRunReason.REWORK
                    if changes_requested else None),
                next_run_reason_detail=(
                    review.statement if changes_requested else None),
            )
            if changes_requested:
                stale_outputs = tuple(
                    replace(binding, current=False)
                    for binding in updated.output_bindings
                )
                updated = replace(
                    updated,
                    output_bindings=stale_outputs,
                    runs=tuple(
                        replace(
                            run,
                            output_bindings=tuple(
                                replace(binding, current=False)
                                for binding in run.output_bindings
                            ),
                        )
                        for run in updated.runs
                    ),
                )
            def apply(value: TeamState) -> TeamState:
                value = self._replace_item(value, updated)
                if changes_requested:
                    return replace(
                        value,
                        status=TeamStatus.ACTIVE,
                        updated_at=time.time(),
                    )
                return value

            return self.store.mutate(team_id, apply)


        def register_interface(
            self,
            interface: TeamInterface,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                member_ids = {
                    member.agent_id for member in value.manifest.members}
                unknown = {
                    *interface.provider_member_ids,
                    *interface.consumer_member_ids,
                } - member_ids
                if unknown:
                    raise ValueError(
                        f"TeamInterface 成员不存在: {unknown}")
                work_item_ids = {
                    item.work_item_id for item in value.work_items}
                missing = set(interface.work_item_ids) - work_item_ids
                if missing:
                    raise ValueError(
                        f"TeamInterface WorkItem 不存在: {missing}")
                interfaces = tuple(
                    item for item in value.interfaces
                    if item.interface_id != interface.interface_id
                )
                return replace(
                    value,
                    interfaces=(*interfaces, interface),
                    updated_at=time.time(),
                )

            return self.store.mutate(interface.team_id, apply)


        def publish_artifact(
            self,
            team_id: str,
            work_item_id: str,
            member_id: str,
            *,
            path: Path,
            publisher: TeamArtifactPublisherPort,
            source_scope: str = "",
            artifact_role: str = "",
            version_group_id: str = "",
        ) -> TeamArtifactDelivery:
            state = self.state(team_id)
            item = state.work_item(work_item_id)
            member = state.manifest.member(member_id)
            if item is None or member is None:
                raise KeyError(f"{team_id}/{work_item_id}/{member_id}")
            delivery = publisher.publish(
                team_id=team_id,
                work_item=item,
                member=member,
                path=path,
                source_scope=source_scope,
            )
            role = (
                artifact_role.strip()
                or str(item.metadata.get("artifact_role") or "").strip()
                or "delivery"
            )
            group = (
                version_group_id.strip()
                or item.requirement_revision_id
                or item.plan_revision_id
                or item.work_item_id
            )
            binding = WorkItemOutputArtifactBinding(
                binding_id="",
                role=role,
                artifact_id=delivery.artifact_id,
                digest=delivery.digest,
                version_group_id=group,
                run_id=item.current_run_id,
                metadata={
                    "name": delivery.name,
                    "media_type": delivery.media_type,
                    "source_scope": source_scope,
                },
            )

            def apply(value: TeamState) -> TeamState:
                current = value.work_item(work_item_id)
                if current is None:
                    return value
                updated = current.advance(
                    status=current.status,
                    output_bindings=(binding,),
                )
                value = value.replace_work_item(updated)
                return replace(
                    value,
                    artifact_deliveries=(
                        *value.artifact_deliveries, delivery),
                    updated_at=time.time(),
                )

            self.store.mutate(team_id, apply)
            return delivery


        def bind_input_artifact(
            self,
            team_id: str,
            work_item_id: str,
            binding: WorkItemInputArtifactBinding,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                item = value.work_item(work_item_id)
                if item is None:
                    raise KeyError(work_item_id)
                delivery = next((
                    record for record in value.artifact_deliveries
                    if record.artifact_id == binding.artifact_id
                ), None)
                if delivery is not None and delivery.digest != binding.digest:
                    raise ValueError(
                        "InputArtifactBinding digest 与 Artifact 不一致")
                updated = item.advance(
                    status=item.status,
                    input_bindings=(binding,),
                )
                return self._replace_item(value, updated)

            return self.store.mutate(team_id, apply)


        def record_run_cost(
            self,
            team_id: str,
            run_id: str,
            *,
            cost_usd: float,
            usage_known: bool = True,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                for item in value.work_items:
                    run = item.run(run_id)
                    if run is None:
                        continue
                    updated_run = replace(
                        run,
                        cost_usd=max(0.0, float(cost_usd)),
                        usage_known=bool(usage_known),
                    )
                    updated = item.advance(
                        status=item.status,
                        run=updated_run,
                    )
                    return self._replace_item(value, updated)
                raise KeyError(run_id)

            return self.store.mutate(team_id, apply)
