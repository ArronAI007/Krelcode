"""Reconciliation of external runs, stop evaluation and team stop."""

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



class TeamSyncOpsMixin(TeamCoordinationHost):
        def sync(self, team_id: str) -> TeamState:
            state = self.state(team_id)
            before_progress = self._progress_fingerprint(state)
            updates: list[TeamWorkItem] = []
            for item in state.work_items:
                if not item.runtime_task_id:
                    run = item.run()
                    if (
                        run is not None
                        and run.status in {
                            WorkItemRunStatus.RUNNING,
                            WorkItemRunStatus.WAITING,
                        }
                        and not item.open_blockers
                    ):
                        blocker = WorkItemBlocker(
                            blocker_id=(
                                f"runtime-dispatch-unconfirmed:{run.run_id}"),
                            work_item_id=item.work_item_id,
                            kind="tool",
                            reason=(
                                "Runtime submission was persisted without a "
                                "task handle; external execution is unknown."),
                            required_condition=(
                                "Inspect the external operation or explicitly "
                                "retry/reassign the WorkItem."),
                            wait_kind="manual",
                            resume_token=run.run_id,
                        )
                        suspended = run.suspend(
                            blocker_ids=(blocker.blocker_id,))
                        updates.append(item.advance(
                            status=TeamWorkItemStatus.WAITING,
                            blocker=blocker,
                            run=suspended,
                        ))
                    continue
                try:
                    runtime_state = self.runtime.inspect(item.runtime_task_id)
                except KeyError:
                    run = item.run()
                    failed_run = (
                        run.finish(
                            status=WorkItemRunStatus.FAILED,
                            outcome="runtime_task_missing",
                            outputs=run.output_bindings,
                            evidence_refs=run.evidence_refs,
                        )
                        if run is not None else None)
                    updates.append(item.advance(
                        status=TeamWorkItemStatus.FAILED,
                        result_ref="runtime_task_missing",
                        run=failed_run,
                    ))
                    continue
                status = runtime_state.status
                run = item.run()
                if status is RuntimeTaskStatus.COMPLETED:
                    result_ref = (
                        runtime_state.result.uri
                        if runtime_state.result is not None else "")
                    completed_run = (
                        run.finish(
                            status=WorkItemRunStatus.COMPLETED,
                            outcome=result_ref or "completed",
                            outputs=run.output_bindings,
                            evidence_refs=runtime_state.evidence_refs,
                            blocker_ids=run.blocker_ids,
                        )
                        if run is not None else None)
                    updates.append(item.advance(
                        status=TeamWorkItemStatus.COMPLETED,
                        result_ref=result_ref,
                        artifact_refs=runtime_state.artifact_refs,
                        evidence_refs=runtime_state.evidence_refs,
                        run=completed_run,
                    ))
                elif status in {
                    RuntimeTaskStatus.FAILED,
                    RuntimeTaskStatus.CANCELLED,
                    RuntimeTaskStatus.TIMED_OUT,
                    RuntimeTaskStatus.INTERRUPTED,
                }:
                    outcome = runtime_state.error or status.value
                    failed_run = (
                        run.finish(
                            status=(
                                WorkItemRunStatus.CANCELLED
                                if status is RuntimeTaskStatus.CANCELLED
                                else WorkItemRunStatus.FAILED),
                            outcome=outcome,
                            outputs=run.output_bindings,
                            evidence_refs=runtime_state.evidence_refs,
                            blocker_ids=run.blocker_ids,
                        )
                        if run is not None else None)
                    updates.append(item.advance(
                        status=TeamWorkItemStatus.FAILED,
                        result_ref=outcome,
                        evidence_refs=runtime_state.evidence_refs,
                        run=failed_run,
                    ))
                elif status in {
                    RuntimeTaskStatus.WAITING,
                    RuntimeTaskStatus.WAITING_STORAGE,
                    RuntimeTaskStatus.PAUSED,
                }:
                    waiting_run = (
                        run.suspend(blocker_ids=run.blocker_ids)
                        if run is not None else None)
                    updates.append(item.advance(
                        status=TeamWorkItemStatus.WAITING,
                        run=waiting_run,
                    ))
                else:
                    updates.append(item.advance(
                        status=TeamWorkItemStatus.RUNNING))
            by_id = {item.work_item_id: item for item in updates}
            now = time.time()
            state = self.store.mutate(
                team_id,
                lambda value: replace(
                    value,
                    work_items=tuple(
                        by_id.get(item.work_item_id, item)
                        for item in value.work_items
                    ),
                    runtime_bindings=tuple(
                        replace(
                            binding,
                            last_seen_at=now,
                            availability=(
                                MemberAvailability.ONLINE
                                if by_id.get(
                                    binding.work_item_id
                                ) is not None
                                and by_id[binding.work_item_id].status in {
                                    TeamWorkItemStatus.RUNNING,
                                    TeamWorkItemStatus.WAITING,
                                }
                                else MemberAvailability.UNKNOWN
                            ),
                        )
                        for binding in value.runtime_bindings
                    ),
                    updated_at=now,
                ),
            )
            after_progress = self._progress_fingerprint(state)
            progressed = after_progress != before_progress
            if state.status in {
                TeamStatus.READY_FOR_ACCEPTANCE,
                TeamStatus.ACCEPTED,
                TeamStatus.ARCHIVED,
                TeamStatus.REJECTED_FOR_REVISION,
                TeamStatus.FAILED,
                TeamStatus.NEEDS_USER,
            }:
                team_status = state.status
            elif all(
                item.status is TeamWorkItemStatus.COMPLETED
                for item in state.work_items
            ):
                team_status = TeamStatus.READY_FOR_ACCEPTANCE
            elif state.open_work_item_blockers or any(
                item.status is TeamWorkItemStatus.WAITING
                for item in state.work_items
            ):
                team_status = TeamStatus.WAITING
            elif any(
                item.status is TeamWorkItemStatus.RUNNING
                for item in state.work_items
            ):
                team_status = TeamStatus.ACTIVE
            elif any(
                item.status in {
                    TeamWorkItemStatus.FAILED,
                    TeamWorkItemStatus.ESCALATED,
                }
                for item in state.work_items
            ):
                team_status = TeamStatus.BLOCKED
            else:
                team_status = TeamStatus.ACTIVE
            now = time.time()
            state = self.store.mutate(
                team_id,
                lambda value: replace(
                    value,
                    status=team_status,
                    no_progress_rounds=(
                        0 if progressed else value.no_progress_rounds + 1),
                    last_progress_at=(
                        now if progressed else value.last_progress_at),
                    updated_at=now,
                ),
            )
            decision = self.stop_decision(team_id, additional_runs=0)
            if decision.should_stop:
                return self._stop_team(team_id, decision)
            return state


        @staticmethod
        def _progress_fingerprint(state: TeamState) -> tuple[str, ...]:
            values: list[str] = []
            for item in state.work_items:
                values.extend((
                    f"item:{item.work_item_id}:"
                    f"{TeamWorkItemStatus(item.status).value}",
                    f"result:{item.work_item_id}:{item.result_ref}",
                    "outputs:" + ",".join(
                        f"{binding.role}:{binding.artifact_id}:"
                        f"{int(binding.current)}"
                        for binding in item.output_bindings
                    ),
                    "blockers:" + ",".join(
                        f"{blocker.blocker_id}:"
                        f"{WorkItemBlockerStatus(blocker.status).value}"
                        for blocker in item.blockers
                    ),
                    "runs:" + ",".join(
                        f"{run.run_id}:"
                        f"{WorkItemRunStatus(run.status).value}:{run.outcome}"
                        for run in item.runs
                    ),
                ))
            values.extend(
                f"finding:{item.finding_id}:{TeamFindingStatus(item.status).value}"
                for item in state.findings)
            values.extend(
                f"conflict:{item.conflict_id}:"
                f"{TeamConflictStatus(item.status).value}"
                for item in state.conflicts)
            return tuple(values)


        def _evaluate_stop(
            self,
            state: TeamState,
            *,
            additional_work_items: int,
            additional_runs: int,
            now: float | None,
        ) -> TeamStopDecision:
            policy = state.manifest.stop_policy
            if state.status in {
                TeamStatus.READY_FOR_ACCEPTANCE,
                TeamStatus.ACCEPTED,
                TeamStatus.ARCHIVED,
                TeamStatus.REJECTED_FOR_REVISION,
            }:
                return TeamStopDecision(should_stop=False)
            if state.stop_decision.should_stop:
                return state.stop_decision
            current = time.time() if now is None else float(now)
            reasons: list[str] = []
            if (
                policy.max_wall_seconds
                and state.manifest.created_at
                and current - state.manifest.created_at
                >= policy.max_wall_seconds
            ):
                reasons.append("max_wall_seconds")
            if policy.max_cost and state.known_cost_usd >= policy.max_cost:
                reasons.append("max_cost")
            if (
                policy.max_work_items
                and len(state.work_items) + max(0, additional_work_items)
                > policy.max_work_items
            ):
                reasons.append("max_work_items")
            if (
                policy.max_total_runs
                and state.total_run_count + max(0, additional_runs)
                > policy.max_total_runs
            ):
                reasons.append("max_total_runs")
            depth = self._manifest_delegation_depth(state.manifest)
            if policy.max_delegation_depth and depth > policy.max_delegation_depth:
                reasons.append("max_delegation_depth")
            if policy.max_retries_per_work_item and any(
                sum(
                    1 for run in item.runs
                    if run.reason in {
                        WorkItemRunReason.RETRY,
                        WorkItemRunReason.RECOVERY,
                        WorkItemRunReason.REASSIGNMENT,
                    }
                ) >= policy.max_retries_per_work_item
                for item in state.work_items
            ):
                reasons.append("max_retries_per_work_item")
            if policy.max_rework_rounds and sum(
                1
                for item in state.work_items
                for run in item.runs
                if run.reason is WorkItemRunReason.REWORK
            ) >= policy.max_rework_rounds:
                reasons.append("max_rework_rounds")
            if (
                policy.max_no_progress_rounds
                and state.no_progress_rounds
                >= policy.max_no_progress_rounds
            ):
                reasons.append("max_no_progress_rounds")
            return TeamStopDecision(
                should_stop=bool(reasons),
                reasons=tuple(reasons),
                action=policy.on_stop,
            )


        def _stop_team(
            self,
            team_id: str,
            decision: TeamStopDecision,
        ) -> TeamState:
            status = {
                TeamStopAction.BLOCKED: TeamStatus.BLOCKED,
                TeamStopAction.FAILED: TeamStatus.FAILED,
                TeamStopAction.NEEDS_USER: TeamStatus.NEEDS_USER,
            }[TeamStopAction(decision.action)]
            return self.store.mutate(
                team_id,
                lambda value: replace(
                    value,
                    status=status,
                    stop_decision=decision,
                    updated_at=time.time(),
                ),
            )
