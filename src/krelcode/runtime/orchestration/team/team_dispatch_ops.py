"""Assignment scheduling: which ready work item goes to which member."""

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



class TeamDispatchOpsMixin(TeamCoordinationHost):
        def dispatch_ready(self, team_id: str) -> tuple[RuntimeTaskHandle, ...]:
            state = self.state(team_id)
            if state.status in {
                TeamStatus.BLOCKED,
                TeamStatus.NEEDS_USER,
                TeamStatus.FAILED,
                TeamStatus.READY_FOR_ACCEPTANCE,
                TeamStatus.ACCEPTED,
                TeamStatus.ARCHIVED,
            }:
                return ()
            completed = {
                item.work_item_id for item in state.work_items
                if item.status is TeamWorkItemStatus.COMPLETED
            }
            handles: list[RuntimeTaskHandle] = []
            for item in state.work_items:
                state = self.state(team_id)
                current = state.work_item(item.work_item_id)
                if current is None:
                    continue
                recoverable = (
                    current.status is TeamWorkItemStatus.RUNNING
                    and not current.runtime_task_id
                    and not current.runs
                )
                if current.status not in {
                    TeamWorkItemStatus.PENDING,
                    TeamWorkItemStatus.READY,
                } and not recoverable:
                    continue
                if not set(current.depends_on).issubset(completed):
                    continue
                if bool(current.metadata.get(
                    "authority_reapproval_required", False
                )):
                    continue
                member, routing_decision = self._choose_member(state, current)
                if member is None:
                    self._escalate_no_member(state, current)
                    continue
                decision = self.stop_decision(
                    team_id, additional_runs=1)
                if decision.should_stop:
                    self._stop_team(state.manifest.team_id, decision)
                    break
                run_number = len(current.runs) + 1
                run_reason = (
                    current.next_run_reason
                    if not current.runs
                    or current.next_run_reason is not WorkItemRunReason.INITIAL
                    else WorkItemRunReason.RETRY
                )
                run = WorkItemRun(
                    run_id="",
                    work_item_id=current.work_item_id,
                    run_number=run_number,
                    reason=run_reason,
                    reason_detail=current.next_run_reason_detail,
                    status=WorkItemRunStatus.RUNNING,
                    executor_member_id=member.agent_id,
                    input_bindings=current.input_bindings,
                    plan_revision_id=current.plan_revision_id,
                    requirement_revision_id=current.requirement_revision_id,
                    requirement_digest=current.requirement_digest,
                    metadata={
                        "attempt": run_number,
                        "team_manifest_version": state.manifest.version,
                        "routing_decision": (
                            routing_decision.to_dict()
                            if routing_decision is not None else {}),
                    },
                )
                previous_run = current.run()
                span_links: tuple[TeamSpanLink, ...] = ()
                if (
                    previous_run is not None
                    and previous_run.trace_context is not None
                ):
                    previous_trace = previous_run.trace_context.trace
                    span_links = (
                        TeamSpanLink(
                            trace_id=previous_trace.trace_id,
                            span_id=previous_trace.span_id,
                            relation="work_item_run_predecessor",
                        ),
                    )
                trace_context = TeamTraceContext.new_root(
                    team_id=team_id,
                    root_task_id=str(
                        state.manifest.metadata.get("root_task_id")
                        or team_id),
                    work_item_id=current.work_item_id,
                    work_item_run_id=run.run_id,
                    session_id=(
                        previous_run.session_id
                        if previous_run is not None else ""),
                    span_links=span_links,
                )
                run = replace(run, trace_context=trace_context)
                adapter = (
                    self.adapter_registry.get(member.adapter_id)
                    if self.adapter_registry is not None
                    and member.adapter_id else None)
                authority_source = self._authority_source_for(
                    state,
                    current,
                    member,
                    adapter=adapter,
                )
                run = replace(
                    run,
                    authority_snapshot=build_authority_snapshot(
                        state.manifest,
                        current,
                        member,
                        state,
                        run,
                        authority_source=authority_source,
                    ),
                )
                reservation = current.advance(
                    status=TeamWorkItemStatus.RUNNING,
                    owner_member_id=member.agent_id,
                    runtime_task_id="",
                    run=run,
                    current_run_id=run.run_id,
                    next_run_reason=WorkItemRunReason.INITIAL,
                    next_run_reason_detail="",
                    increment_attempt=True,
                )
                assigned = self.store.mutate(
                    team_id,
                    lambda value: self._replace_item(value, reservation),
                )
                try:
                    build_submission = getattr(
                        adapter, "build_submission", None)
                    submission = (
                        build_submission(
                            assigned.manifest,
                            reservation,
                            member,
                            assigned,
                        )
                        if callable(build_submission)
                        else self.submission_factory.build(
                            assigned.manifest,
                            reservation,
                            member,
                            assigned,
                        )
                    )
                    if not submission.task.task_id:
                        raise ValueError("Team submission 必须提供稳定 task_id")
                    handle = self.runtime.submit(
                        submission.task, submission.executor)
                except Exception as exc:
                    failed_run = run.finish(
                        status=WorkItemRunStatus.FAILED,
                        outcome=(
                            f"dispatch_error:{type(exc).__name__}: {exc}"),
                        outputs=current.current_outputs,
                        evidence_refs=current.evidence_refs,
                    )
                    self.store.mutate(
                        team_id,
                        lambda value: self._replace_item(
                            value,
                            reservation.advance(
                                status=TeamWorkItemStatus.FAILED,
                                result_ref=f"dispatch_error:{type(exc).__name__}: {exc}",
                                run=failed_run,
                            ),
                        ),
                    )
                    continue
                running_trace_context = (
                    run.trace_context.with_session(submission.session_id)
                    if run.trace_context is not None else None)
                running_run = replace(
                    run,
                    runtime_task_id=handle.task_id,
                    session_id=submission.session_id,
                    workspace_ref=submission.workspace_ref,
                    environment_ref=submission.environment_ref,
                    trace_context=running_trace_context,
                    metadata={
                        **dict(run.metadata),
                        "remote_task_id": submission.remote_task_id,
                    },
                )
                updated = reservation.advance(
                    status=TeamWorkItemStatus.RUNNING,
                    runtime_task_id=handle.task_id,
                    run=running_run,
                )
                communication_contract = (
                    submission.communication_contract
                    or CommunicationContract())
                adapter_manifest = (
                    assigned.adapter_manifest(member.adapter_id)
                    if member.adapter_id else None)
                if adapter_manifest is None and adapter is not None:
                    candidate = getattr(adapter, "manifest", None)
                    if isinstance(candidate, MemberAdapterManifest):
                        adapter_manifest = candidate
                declared_contract = (
                    adapter_manifest.communication_contract
                    if adapter_manifest is not None
                    else communication_contract)
                communication_negotiation = (
                    submission.communication_negotiation
                    or negotiate_communication_contract(
                        declared_contract,
                        communication_contract,
                        selected_update_mode=(
                            "remote"
                            if submission.remote_task_id else "local"),
                    )
                )
                communication_contract = (
                    communication_negotiation.effective_contract)
                binding = TeamMemberRuntimeBinding(
                    binding_id="",
                    team_id=team_id,
                    work_item_id=updated.work_item_id,
                    member_id=member.agent_id,
                    adapter_id=(
                        member.adapter_id or "submission-factory"),
                    local_task_id=handle.task_id,
                    remote_task_id=submission.remote_task_id,
                    session_id=submission.session_id,
                    workspace_ref=submission.workspace_ref,
                    environment_ref=submission.environment_ref,
                    communication_contract=communication_contract,
                    communication_negotiation=communication_negotiation,
                )

                def record_assignment(value: TeamState) -> TeamState:
                    value = self._replace_item(value, updated)
                    value = replace(
                        value,
                        runtime_bindings=(
                            *value.runtime_bindings, binding),
                        updated_at=time.time(),
                    )
                    return self._append_message(
                        value,
                        self._assignment_message(
                            value.manifest, updated, member),
                    )

                self.store.mutate(team_id, record_assignment)
                handles.append(handle)
            return tuple(handles)


        def _prepare_existing_work_item(
            self,
            team_id: str,
            work_item_id: str,
            *,
            run_reason: WorkItemRunReason,
            reason: str,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                item = value.work_item(work_item_id)
                if item is None:
                    raise KeyError(work_item_id)
                run = item.run()
                superseded = (
                    run.supersede(reason)
                    if run is not None and run.status not in {
                        WorkItemRunStatus.COMPLETED,
                        WorkItemRunStatus.FAILED,
                        WorkItemRunStatus.CANCELLED,
                        WorkItemRunStatus.SUPERSEDED,
                    }
                    else None
                )
                updated = item.advance(
                    status=TeamWorkItemStatus.READY,
                    runtime_task_id="",
                    run=superseded,
                    next_run_reason=run_reason,
                    next_run_reason_detail=reason,
                )
                if run_reason is WorkItemRunReason.REWORK:
                    updated = replace(
                        updated,
                        output_bindings=tuple(
                            replace(binding, current=False)
                            for binding in updated.output_bindings
                        ),
                        runs=tuple(
                            replace(
                                run_item,
                                output_bindings=tuple(
                                    replace(binding, current=False)
                                    for binding in run_item.output_bindings
                                ),
                            )
                            for run_item in updated.runs
                        ),
                    )
                value = self._replace_item(value, updated)
                return replace(
                    value,
                    status=TeamStatus.ACTIVE,
                    updated_at=time.time(),
                )

            return self.store.mutate(team_id, apply)


        @staticmethod
        def _assignment_message(
            manifest: TeamManifest,
            item: TeamWorkItem,
            member: TeamMember,
        ) -> TeamMessage:
            return TeamMessage(
                message_id="",
                team_id=manifest.team_id,
                sender_member_id=manifest.owner_member_id,
                recipient_member_id=member.agent_id,
                kind=TeamMessageKind.TASK_ASSIGNMENT,
                payload={
                    "event": "work_item_assigned",
                    "work_item_id": item.work_item_id,
                    "run_id": item.current_run_id,
                },
                work_item_id=item.work_item_id,
                state_ref=TeamStateOpsMixin._work_item_state_ref(item),
                artifact_refs=tuple(
                    binding.artifact_id for binding in item.current_outputs),
                revision_ids=TeamStateOpsMixin._work_item_revision_ids(item),
                visibility=TeamMessageVisibility.WORK_ITEM,
                visible_member_ids=(
                    *item.assignment.participants,
                    member.agent_id,
                ),
                deduplication_key=(
                    f"assignment:{item.work_item_id}:{item.attempts}"),
                trace_context=TeamStateOpsMixin._item_trace_context(item),
            )
