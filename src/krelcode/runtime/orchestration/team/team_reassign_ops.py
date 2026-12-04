"""Reassignment and authority-narrowing handoff."""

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



class TeamReassignOpsMixin(TeamCoordinationHost):
        async def reassign(
            self,
            team_id: str,
            work_item_id: str,
            *,
            member_id: str,
            reason: str,
            known_state: Mapping[str, object] | None = None,
        ) -> TeamWorkItem:
            state = self.state(team_id)
            item = state.work_item(work_item_id)
            if item is None:
                raise KeyError(work_item_id)
            member = state.manifest.member(member_id)
            if member is None or not member.accepts(
                role=item.role,
                capabilities=item.required_capabilities,
            ):
                raise NoEligibleTeamMember(
                    f"{member_id} 不满足 {work_item_id} 的能力要求")
            decision = self.stop_decision(
                team_id, additional_runs=1)
            if decision.should_stop:
                self._stop_team(team_id, decision)
                raise RuntimeError(
                    "TeamStopPolicy 已阻止重派: "
                    + ", ".join(decision.reasons))
            old_task_id = item.runtime_task_id
            old_owner = item.owner_member_id
            checkpoint_id = ""
            if old_task_id:
                try:
                    runtime_state = self.runtime.inspect(old_task_id)
                    if runtime_state.checkpoint is not None:
                        checkpoint_id = runtime_state.checkpoint.checkpoint_id
                    if not runtime_state.status.terminal:
                        await self.runtime.cancel(old_task_id)
                except KeyError:
                    pass
            current_run = item.run()
            authority_intersection = (
                intersect_authority(
                    current_run.authority_snapshot,
                    member,
                    workspace_ref=str(
                        item.metadata.get("workspace_ref")
                        or member.metadata.get("workspace_ref")
                        or ""),
                )
                if (
                    current_run is not None
                    and current_run.authority_snapshot is not None
                ) else None
            )
            authority_boundary = (
                current_run.authority_snapshot.boundary
                if (
                    current_run is not None
                    and current_run.authority_snapshot is not None
                ) else None
            )
            current_outputs = item.current_outputs
            handoff = TeamHandoff(
                handoff_id="",
                work_item_id=work_item_id,
                from_member_id=old_owner,
                to_member_id=member_id,
                reason=reason,
                known_state=known_state or {},
                known_context=self._handoff_known_context(
                    item, known_state or {}),
                artifact_refs=tuple(
                    binding.artifact_id for binding in current_outputs),
                input_bindings=item.input_bindings,
                output_bindings=current_outputs,
                blocker_ids=tuple(
                    blocker.blocker_id for blocker in item.open_blockers),
                review_ids=tuple(
                    review.review_id for review in item.reviews
                    if review.decision is TeamReviewDecision.ACCEPTED),
                source_run_id=(
                    current_run.run_id if current_run is not None else ""),
                plan_revision_id=item.plan_revision_id,
                requirement_revision_id=item.requirement_revision_id,
                requirement_digest=item.requirement_digest,
                recovery_checkpoint_id=checkpoint_id,
                authority_boundary=authority_boundary,
                authority_intersection=authority_intersection,
            )
            run = item.run()
            superseded_run = (
                run.supersede(f"reassigned: {reason}")
                if run is not None and run.status not in {
                    WorkItemRunStatus.COMPLETED,
                    WorkItemRunStatus.FAILED,
                    WorkItemRunStatus.CANCELLED,
                    WorkItemRunStatus.SUPERSEDED,
                } else None
            )
            approval_required = bool(
                authority_intersection is not None
                and authority_intersection.reapproval_required)
            authority_blocker = (
                WorkItemBlocker(
                    blocker_id=(
                        f"authority-reapproval:{handoff.handoff_id}"),
                    work_item_id=work_item_id,
                    kind="approval",
                    reason="execution_subject_changed",
                    required_condition=(
                        "Approve the narrowed authority boundary for the "
                        "new execution subject."),
                    wait_kind="authorization",
                    resume_token=handoff.handoff_id,
                    evidence_refs=(
                        authority_boundary.boundary_id,
                    ) if authority_boundary is not None else (),
                    metadata={
                        "authority_intersection": (
                            authority_intersection.to_dict()
                            if authority_intersection is not None else {}),
                    },
                )
                if approval_required else None
            )
            updated = item.advance(
                status=(
                    TeamWorkItemStatus.WAITING
                    if approval_required else TeamWorkItemStatus.READY),
                owner_member_id=member_id,
                runtime_task_id="",
                assignment=replace(
                    item.assignment,
                    executor_member_ids=tuple(
                        member_id if value == old_owner else value
                        for value in item.assignment.executor_member_ids
                    ),
                ),
                handoff=handoff,
                run=superseded_run,
                blocker=authority_blocker,
                next_run_reason=WorkItemRunReason.REASSIGNMENT,
                next_run_reason_detail=reason,
            )
            if authority_intersection is not None:
                updated = replace(
                    updated,
                    metadata={
                        **dict(updated.metadata),
                        "authority_boundary": (
                            authority_boundary.to_dict()
                            if authority_boundary is not None else {}),
                        "authority_intersection": (
                            authority_intersection.to_dict()),
                        "authority_reapproval_required": approval_required,
                    },
                )

            def apply(value: TeamState) -> TeamState:
                value = self._replace_item(value, updated)
                value = self._append_message(
                    value,
                    TeamMessage(
                        message_id="",
                        team_id=team_id,
                        sender_member_id=old_owner,
                        recipient_member_id=member_id,
                        kind=TeamMessageKind.HANDOFF,
                        work_item_id=updated.work_item_id,
                        state_ref=self._work_item_state_ref(updated),
                        artifact_refs=tuple(
                            binding.artifact_id
                            for binding in updated.current_outputs),
                        revision_ids=self._work_item_revision_ids(updated),
                        visibility=TeamMessageVisibility.WORK_ITEM,
                        visible_member_ids=(
                            *updated.assignment.participants,
                            updated.owner_member_id,
                        ),
                        deduplication_key=f"handoff:{handoff.handoff_id}",
                        trace_context=(
                            current_run.trace_context
                            if current_run is not None else None),
                        payload={
                            "event": "handoff",
                            "handoff_id": handoff.handoff_id,
                            "source_run_id": handoff.source_run_id,
                        },
                    ),
                )
                return replace(
                    value,
                    status=(
                        TeamStatus.WAITING
                        if approval_required else TeamStatus.ACTIVE),
                    updated_at=time.time(),
                )

            self.store.mutate(team_id, apply)
            return updated


        def approve_authority_reassignment(
            self,
            team_id: str,
            work_item_id: str,
            *,
            actor_id: str,
            approval_case_id: str,
            reason: str = "",
            capability_grant_id: str = "",
            credential_grant_ids: Sequence[str] = (),
        ) -> TeamState:
            """Authorize a reassigned execution subject without widening scope."""
            state = self.state(team_id)
            item = state.work_item(work_item_id)
            if item is None:
                raise KeyError(work_item_id)
            if not bool(item.metadata.get(
                "authority_reapproval_required", False
            )):
                raise ValueError("WorkItem 没有待审批的权限交接")
            actor = str(actor_id or "").strip()
            case_id = str(approval_case_id or "").strip()
            if not actor or not case_id:
                raise ValueError("权限交接审批需要 actor/approval_case")
            intersection_raw = item.metadata.get("authority_intersection")
            intersection_metadata: Mapping[str, object] = {}
            if isinstance(intersection_raw, Mapping):
                nested_metadata = intersection_raw.get("metadata")
                if isinstance(nested_metadata, Mapping):
                    intersection_metadata = nested_metadata
            if (
                bool(intersection_metadata.get(
                    "capability_reissue_required", False))
                and not capability_grant_id
            ):
                raise ValueError("权限交接需要新的 Capability Grant")
            if (
                bool(intersection_metadata.get(
                    "credential_reissue_required", False))
                and not credential_grant_ids
            ):
                raise ValueError("权限交接需要新的 Credential Grant")
            pending_handoff_id = (
                item.handoffs[-1].handoff_id if item.handoffs else "")
            resolved: list[WorkItemBlocker] = []
            authority_blocker_found = False
            for blocker in item.blockers:
                if (
                    blocker.kind is WorkItemBlockerKind.APPROVAL
                    and blocker.status is WorkItemBlockerStatus.OPEN
                    and blocker.resume_token == pending_handoff_id
                ):
                    resolved.append(blocker.resolve())
                    authority_blocker_found = True
                else:
                    resolved.append(blocker)
            if not authority_blocker_found:
                raise ValueError("缺少待审批的授权交接 Blocker")
            now = time.time()
            updated = replace(
                item,
                status=TeamWorkItemStatus.READY,
                blockers=tuple(resolved),
                runtime_task_id="",
                next_run_reason=WorkItemRunReason.REASSIGNMENT,
                next_run_reason_detail=reason or "authority reapproved",
                metadata={
                    **dict(item.metadata),
                    "authority_reapproval_required": False,
                    "approval_case_id": case_id,
                    "capability_grant_id": str(
                        capability_grant_id or ""),
                    "credential_grant_ids": list(credential_grant_ids),
                    "approved_by": actor,
                    "authority_approved_at": now,
                },
                updated_at=now,
            )
            current_run = item.run()
            message = TeamMessage(
                message_id="",
                team_id=team_id,
                sender_member_id=actor,
                recipient_member_id=updated.owner_member_id,
                kind=TeamMessageKind.STATUS,
                payload={
                    "event": "authority_reapproved",
                    "approval_case_id": case_id,
                    "work_item_id": work_item_id,
                },
                work_item_id=work_item_id,
                state_ref=self._work_item_state_ref(updated),
                revision_ids=self._work_item_revision_ids(updated),
                visibility=TeamMessageVisibility.WORK_ITEM,
                visible_member_ids=updated.assignment.participants,
                deduplication_key=f"authority-approval:{case_id}",
                trace_context=(
                    current_run.trace_context
                    if current_run is not None else None),
            )

            def apply(value: TeamState) -> TeamState:
                return self._append_message(
                    self._replace_item(value, updated),
                    message,
                )

            return self.store.mutate(team_id, apply)


        def _authority_source_for(
            self,
            state: TeamState,
            item: TeamWorkItem,
            member: TeamMember,
            *,
            adapter: object | None,
        ) -> Mapping[str, object]:
            for candidate in (
                adapter,
                self.submission_factory,
            ):
                if candidate is None:
                    continue
                authority_source = getattr(candidate, "authority_source", None)
                if callable(authority_source):
                    source = authority_source(
                        state.manifest, item, member, state)
                    if isinstance(source, Mapping):
                        return source
                template = getattr(candidate, "template", None)
                if isinstance(template, RuntimeTask):
                    return {
                        "identity": template.identity,
                        "capability_grant": template.capability_grant,
                        "tool_allowlist": template.tool_allowlist,
                        "metadata": dict(template.metadata),
                    }
            return {"metadata": {}}


        @staticmethod
        def _handoff_known_context(
            item: TeamWorkItem,
            known_state: Mapping[str, object],
        ) -> DelegationKnownContext:
            raw_context = known_state.get("known_context")
            base = DelegationKnownContext.from_mapping(
                raw_context if isinstance(raw_context, Mapping) else None)

            def values(name: str) -> tuple[str, ...]:
                raw = known_state.get(name)
                if isinstance(raw, str):
                    return (raw,)
                if isinstance(raw, (list, tuple, set, frozenset)):
                    return tuple(
                        str(value).strip() for value in raw
                        if str(value).strip())
                return ()

            current_run = item.run()
            completed = tuple(dict.fromkeys((
                *base.completed_work,
                *values("completed_work"),
                *(
                    f"{binding.role}:{binding.artifact_id}"
                    for binding in item.current_outputs
                ),
            )))
            blockers = tuple(dict.fromkeys((
                *base.blockers,
                *values("blockers"),
                *(blocker.reason for blocker in item.open_blockers),
            )))
            attempted = tuple(dict.fromkeys((
                *base.attempted,
                *values("attempted"),
                *(
                    f"{WorkItemRunReason(run.reason).value}:"
                    f"{run.reason_detail or run.outcome}"
                    for run in item.runs
                    if current_run is None or run.run_id != current_run.run_id
                ),
            )))
            return DelegationKnownContext(
                facts=tuple(dict.fromkeys((*base.facts, *values("facts")))),
                assumptions=tuple(dict.fromkeys((
                    *base.assumptions, *values("assumptions")))),
                decisions=tuple(dict.fromkeys((
                    *base.decisions, *values("decisions")))),
                completed_work=completed,
                blockers=blockers,
                attempted=attempted,
                metadata={
                    **dict(base.metadata),
                    "source_run_id": (
                        current_run.run_id if current_run is not None else ""),
                },
            )
