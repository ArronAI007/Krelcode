"""Runtime task submission templates for team members."""

from __future__ import annotations

import time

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
from .team_observability import (
    TeamObservationProjector,
    TeamObservabilityRecord,
)

from .team_ports import (
    TeamArtifactPublisherPort,
    TeamMemberAdapterRegistryPort,
    TeamMessageTransportPort,
    TeamRuntimeSubmission,
    TeamSubmissionFactoryPort,
)


class TemplateTeamSubmissionFactory:
    """Clone one RuntimeTask template for local or remote team members."""

    def __init__(
        self,
        template: RuntimeTask,
        executor_for: Callable[[TeamMember], RuntimeTaskExecutorPort],
    ) -> None:
        self.template = template
        self.executor_for = executor_for

    def build(
        self,
        manifest: TeamManifest,
        work_item: TeamWorkItem,
        member: TeamMember,
        team_state: TeamState,
    ) -> TeamRuntimeSubmission:
        team_context = TeamContextView.from_state(
            team_state,
            member_id=member.agent_id,
            work_item_id=work_item.work_item_id,
        )
        current_run = work_item.run()
        authority_snapshot = (
            current_run.authority_snapshot
            if current_run is not None else None)
        trace_context = (
            current_run.trace_context
            if current_run is not None else None)
        run_key = (
            current_run.run_id
            if current_run is not None
            else f"attempt-{work_item.attempts + 1}"
        )
        task_id = (
            f"team:{manifest.team_id}:{work_item.work_item_id}:"
            f"{member.agent_id}:{run_key}"
        )
        reassigned_authority = isinstance(
            work_item.metadata.get("authority_intersection"), Mapping)
        capability_grant = self.template.capability_grant
        if (
            capability_grant is not None
            and authority_snapshot is not None
            and authority_snapshot.capability_grant_id
        ):
            capability_grant = replace(
                capability_grant,
                grant_id=authority_snapshot.capability_grant_id,
                task_id=task_id,
                metadata={
                    **dict(capability_grant.metadata),
                    "team_authority_snapshot_id": (
                        authority_snapshot.snapshot_id),
                    "team_authority_digest": authority_snapshot.digest,
                },
            )
        communication_raw = self.template.metadata.get(
            "communication_contract")
        requested_communication = CommunicationContract.from_dict(
            communication_raw
            if isinstance(communication_raw, Mapping) else None)
        adapter_manifest = team_state.adapter_manifest(member.adapter_id)
        remote_communication = (
            adapter_manifest.communication_contract
            if adapter_manifest is not None else requested_communication)
        communication_negotiation = negotiate_communication_contract(
            remote_communication,
            requested_communication,
            selected_update_mode="task",
        )
        application = replace(
            self.template.application,
            goal=work_item.objective,
            metadata={
                **dict(self.template.application.metadata),
                "team_context_view": team_context.to_dict(),
                "team_authority": (
                    authority_snapshot.to_dict()
                    if authority_snapshot is not None else None),
                "team_trace_context": (
                    trace_context.to_dict()
                    if trace_context is not None else None),
                "communication_contract": (
                    communication_negotiation.effective_contract.to_dict()),
                "communication_negotiation": (
                    communication_negotiation.to_dict()),
            },
            acceptance=replace(
                self.template.application.acceptance,
                criteria=(
                    work_item.acceptance_criteria
                    or manifest.acceptance_criteria
                    or self.template.application.acceptance.criteria),
            ),
        )
        task = replace(
            self.template,
            task_id=task_id,
            business_task_id=task_id,
            runtime_execution_id=task_id,
            idempotency_key=(
                f"team:{manifest.team_id}:{work_item.work_item_id}:"
                f"{member.agent_id}:{run_key}"
            ),
            parent_task_id=manifest.team_id,
            root_task_id=(
                trace_context.root_task_id
                if trace_context is not None else manifest.team_id),
            executor=member.agent_id,
            tool_allowlist=(
                authority_snapshot.allowed_tools
                if (
                    authority_snapshot is not None
                    and authority_snapshot.allowed_tools)
                else (
                    member.allowed_tools
                    if member.allowed_tools
                    else self.template.tool_allowlist)),
            capability_grant=capability_grant,
            message=work_item.objective,
            application=application,
            metadata={
                **dict(self.template.metadata),
                "team_id": manifest.team_id,
                "team_member_id": member.agent_id,
                "team_role": member.role,
                "team_work_item_id": work_item.work_item_id,
                "team_permission_mode": member.permission_mode,
                "team_mcp_servers": list(
                    authority_snapshot.allowed_mcp_servers
                    if (
                        authority_snapshot is not None
                        and authority_snapshot.allowed_mcp_servers)
                    else member.mcp_servers),
                "team_authority_snapshot_id": (
                    authority_snapshot.snapshot_id
                    if authority_snapshot is not None else ""),
                "team_authority_digest": (
                    authority_snapshot.digest
                    if authority_snapshot is not None else ""),
                "team_authority_boundary_id": (
                    authority_snapshot.boundary.boundary_id
                    if authority_snapshot is not None else ""),
                "team_work_item_run_id": (
                    authority_snapshot.work_item_run_id
                    if authority_snapshot is not None else ""),
                "team_root_task_id": (
                    trace_context.root_task_id
                    if trace_context is not None else ""),
                "delegation_id": (
                    authority_snapshot.delegation_id
                    if authority_snapshot is not None else ""),
                "delegation_digest": (
                    authority_snapshot.delegation_digest
                    if authority_snapshot is not None else ""),
                "authority_digest": (
                    authority_snapshot.authority_digest
                    if authority_snapshot is not None else ""),
                "capability_grant_id": (
                    authority_snapshot.capability_grant_id
                    if authority_snapshot is not None else ""),
                "credential_grant_ids": list(
                    authority_snapshot.credential_grant_ids
                    if authority_snapshot is not None else ()),
                "credential_grants": (
                    [] if reassigned_authority
                    else self.template.metadata.get("credential_grants", [])),
                "approval_case_id": (
                    authority_snapshot.approval_case_id
                    if authority_snapshot is not None else ""),
                "policy_version": (
                    authority_snapshot.policy_version
                    if authority_snapshot is not None else ""),
                "team_trace_context": (
                    trace_context.to_dict()
                    if trace_context is not None else None),
                "gateway_trace_id": (
                    trace_context.trace.trace_id
                    if trace_context is not None else ""),
                "gateway_traceparent": (
                    trace_context.traceparent
                    if trace_context is not None else ""),
                "gateway_trace_state": (
                    dict(trace_context.trace.trace_state)
                    if trace_context is not None else {}),
                "team_span_links": (
                    [
                        item.to_dict()
                        for item in trace_context.span_links
                    ]
                    if trace_context is not None else []),
                "communication_contract": (
                    communication_negotiation.effective_contract.to_dict()),
                "communication_negotiation": (
                    communication_negotiation.to_dict()),
            },
        )
        return TeamRuntimeSubmission(
            task=task,
            executor=self.executor_for(member),
            remote_task_id="",
            communication_contract=(
                communication_negotiation.effective_contract),
            communication_negotiation=communication_negotiation,
        )


__all__ = ["TemplateTeamSubmissionFactory"]
