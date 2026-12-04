"""Member lifecycle: adapter registration, probing, joining, leaving, preflight."""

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



class TeamMembershipOpsMixin(TeamCoordinationHost):
        def register_adapter_manifest(
            self,
            team_id: str,
            manifest: MemberAdapterManifest,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                manifests = tuple(
                    manifest if item.adapter_id == manifest.adapter_id else item
                    for item in value.adapter_manifests
                )
                if value.adapter_manifest(manifest.adapter_id) is None:
                    manifests = (*manifests, manifest)
                return replace(
                    value,
                    adapter_manifests=manifests,
                    updated_at=time.time(),
                )

            return self.store.mutate(team_id, apply)


        def record_adapter_probe(
            self,
            team_id: str,
            probe: MemberAdapterProbe,
        ) -> TeamState:
            return self.store.mutate(
                team_id,
                lambda value: replace(
                    value,
                    adapter_probes=(*value.adapter_probes, probe),
                    updated_at=time.time(),
                ),
            )


        async def probe_member(
            self,
            team_id: str,
            member_id: str,
            *,
            workspace_ref: str = "",
        ) -> MemberAdapterProbe:
            if self.adapter_registry is None:
                raise RuntimeError("Team adapter registry 未配置")
            state = self.state(team_id)
            member = state.manifest.member(member_id)
            if member is None:
                raise KeyError(member_id)
            adapter = self.adapter_registry.get(member.adapter_id)
            if adapter is None:
                raise KeyError(member.adapter_id)
            probe_method = getattr(adapter, "probe", None)
            if not callable(probe_method):
                raise RuntimeError("Member adapter 不支持 probe")
            probe = await probe_method(member, workspace_ref=workspace_ref)
            if not isinstance(probe, MemberAdapterProbe):
                raise TypeError("Member adapter probe 返回值无效")
            self.record_adapter_probe(team_id, probe)
            return probe


        def record_runtime_binding(
            self,
            binding: TeamMemberRuntimeBinding,
        ) -> TeamState:
            def apply(value: TeamState) -> TeamState:
                bindings = tuple(
                    item for item in value.runtime_bindings
                    if item.binding_id != binding.binding_id
                )
                return replace(
                    value,
                    runtime_bindings=(*bindings, binding),
                    updated_at=time.time(),
                )

            return self.store.mutate(binding.team_id, apply)


        def preflight(
            self,
            team_id: str,
            work_item_id: str,
            member_id: str,
            *,
            now: float | None = None,
        ) -> MemberPreflightResult:
            state = self.state(team_id)
            item = state.work_item(work_item_id)
            member = state.manifest.member(member_id)
            if item is None or member is None:
                return MemberPreflightResult(
                    allowed=False, reasons=("member_or_work_item_missing",))
            if not member.accepts(
                role=item.role,
                capabilities=item.required_capabilities,
            ):
                return MemberPreflightResult(
                    allowed=False, reasons=("capability_mismatch",))
            if not member.adapter_id:
                return MemberPreflightResult(allowed=True)
            adapter = state.adapter_manifest(member.adapter_id)
            if adapter is None:
                if self.adapter_registry is None:
                    return MemberPreflightResult(
                        allowed=False,
                        reasons=("adapter_manifest_missing",),
                        adapter_id=member.adapter_id,
                    )
                registry_adapter = self.adapter_registry.get(member.adapter_id)
                adapter_manifest = getattr(
                    registry_adapter, "manifest", None)
                if not isinstance(adapter_manifest, MemberAdapterManifest):
                    return MemberPreflightResult(
                        allowed=False,
                        reasons=("adapter_manifest_missing",),
                        adapter_id=member.adapter_id,
                    )
                adapter = adapter_manifest
            reasons: list[str] = []
            if not adapter.supports("submit"):
                reasons.append("submit_unsupported")
            workspace_mode = str(
                item.metadata.get(
                    "workspace_mode",
                    state.manifest.metadata.get("workspace_mode", "none"),
                ) or "none")
            if not adapter.supports_workspace(workspace_mode):
                reasons.append("workspace_mode_unsupported")
            probe = state.latest_probe(member.adapter_id, member.agent_id)
            current = time.time() if now is None else float(now)
            if probe is None or not probe.healthy(now=current):
                reasons.append("adapter_probe_unhealthy")
            binding = next((
                item for item in reversed(state.runtime_bindings)
                if item.member_id == member.agent_id
            ), None)
            if binding is not None and not binding.available(
                stale_after_seconds=self.binding_stale_after_seconds,
                now=current,
            ):
                reasons.append("member_binding_stale")
            return MemberPreflightResult(
                allowed=not reasons,
                reasons=tuple(reasons),
                adapter_id=member.adapter_id,
                probe_id=probe.probe_id if probe is not None else "",
            )


        def add_member(
            self,
            team_id: str,
            member: TeamMember,
            *,
            actor_id: str,
            role_ids: Sequence[str] = (),
        ) -> TeamState:
            state = self.state(team_id)
            if state.manifest.member(member.agent_id) is not None:
                raise ValueError(f"成员已加入 Team: {member.agent_id}")
            roles = tuple(role_ids) or member.all_role_ids
            self._validate_member_roles(state.manifest, roles)
            previous = state.latest_membership(member.agent_id)
            revision = TeamMembershipRevision(
                revision_id="",
                team_id=team_id,
                member_id=member.agent_id,
                role_ids=roles,
                status=TeamMembershipStatus.ACTIVE,
                actor_id=actor_id,
                reason="membership added",
                previous_revision_id=(
                    previous.revision_id if previous is not None else ""),
            )
            resolved_member = replace(member, role_ids=roles)
            manifest = replace(
                state.manifest,
                members=(*state.manifest.members, resolved_member),
                version=state.manifest.version + 1,
            )
            return self.store.mutate(
                team_id,
                lambda value: replace(
                    value,
                    manifest=manifest,
                    membership_revisions=(
                        *value.membership_revisions, revision),
                    updated_at=time.time(),
                ),
            )


        async def leave_member(
            self,
            team_id: str,
            member_id: str,
            *,
            actor_id: str,
            reason: str,
            replacements: Mapping[str, str] | None = None,
            governance_successor: str = "",
        ) -> TeamState:
            state = self.state(team_id)
            member = state.manifest.member(member_id)
            if member is None:
                raise KeyError(member_id)
            replacement_map = dict(replacements or {})
            for item in state.work_items:
                assigned = {
                    item.owner_member_id,
                    *item.assignment.executor_member_ids,
                    *item.assignment.reviewer_member_ids,
                }
                if (
                    member_id not in assigned
                    or TeamWorkItemStatus(item.status).terminal
                ):
                    continue
                replacement = replacement_map.get(item.work_item_id)
                if replacement is None:
                    replacement = self._replacement_member_id(
                        state, item, member_id)
                if replacement and member_id in {
                    item.owner_member_id,
                    *item.assignment.executor_member_ids,
                }:
                    await self.reassign(
                        team_id,
                        item.work_item_id,
                        member_id=replacement,
                        reason=reason,
                        known_state={
                            "membership_revision": "member_left",
                            "left_member_id": member_id,
                        },
                    )
                elif member_id in {
                    item.owner_member_id,
                    *item.assignment.executor_member_ids,
                }:
                    self._escalate_no_member(state, item)
                elif item.assignment.reviewer_member_ids:
                    current = self.state(team_id).work_item(
                        item.work_item_id)
                    if current is None:
                        continue
                    reviewers = tuple(
                        replacement if value == member_id else value
                        for value in current.assignment.reviewer_member_ids
                    )
                    assignment = replace(
                        current.assignment,
                        reviewer_member_ids=reviewers,
                    )
                    updated = current.advance(
                        status=current.status,
                        assignment=assignment,
                    )
                    def apply_reviewer_replacement(
                        value: TeamState,
                    ) -> TeamState:
                        return self._replace_item(value, updated)

                    self.store.mutate(team_id, apply_reviewer_replacement)
            state = self.state(team_id)
            governance_fields = {
                "owner_member_id": state.manifest.owner_member_id,
                "arbitration_member_id": (
                    state.manifest.arbitration_member_id),
                "final_approver": state.manifest.final_approver,
            }
            for field_name, governance_current in tuple(
                governance_fields.items()
            ):
                if governance_current != member_id:
                    continue
                if not governance_successor:
                    raise ValueError(
                        f"{field_name} 转移需要 governance_successor")
                if state.manifest.member(governance_successor) is None:
                    raise ValueError("governance successor 不在团队中")
                governance_fields[field_name] = governance_successor
            previous = state.latest_membership(member_id)
            revision = TeamMembershipRevision(
                revision_id="",
                team_id=team_id,
                member_id=member_id,
                role_ids=member.all_role_ids,
                status=TeamMembershipStatus.LEFT,
                actor_id=actor_id,
                reason=reason,
                previous_revision_id=(
                    previous.revision_id if previous is not None else ""),
            )
            remaining = tuple(
                item for item in state.manifest.members
                if item.agent_id != member_id
            )
            final_work_items: list[TeamWorkItem] = []
            for item in state.work_items:
                replacement = (
                    replacement_map.get(item.work_item_id)
                    or governance_successor
                )

                def replace_participant(values: Sequence[str]) -> tuple[str, ...]:
                    output: list[str] = []
                    for value in values:
                        if value != member_id:
                            output.append(value)
                        elif replacement:
                            output.append(replacement)
                    return tuple(dict.fromkeys(output))

                assignment = replace(
                    item.assignment,
                    executor_member_ids=replace_participant(
                        item.assignment.executor_member_ids),
                    reviewer_member_ids=replace_participant(
                        item.assignment.reviewer_member_ids),
                    observer_member_ids=tuple(
                        value for value in (
                            item.assignment.observer_member_ids)
                        if value != member_id),
                    decision_owner=(
                        replacement
                        if item.assignment.decision_owner == member_id
                        else item.assignment.decision_owner),
                )
                final_work_items.append(replace(
                    item, assignment=assignment))
            work_items = tuple(final_work_items)
            manifest = replace(
                state.manifest,
                members=remaining,
                version=state.manifest.version + 1,
                owner_member_id=governance_fields["owner_member_id"],
                arbitration_member_id=governance_fields[
                    "arbitration_member_id"],
                final_approver=governance_fields["final_approver"],
            )
            return self.store.mutate(
                team_id,
                lambda value: replace(
                    value,
                    manifest=manifest,
                    work_items=work_items,
                    membership_revisions=(
                        *value.membership_revisions, revision),
                    updated_at=time.time(),
                ),
            )


        def _choose_member(
            self,
            state: TeamState,
            item: TeamWorkItem,
        ) -> tuple[TeamMember | None, TeamRoutingDecision | None]:
            eligible = state.manifest.eligible_members(
                role=item.role,
                capabilities=item.required_capabilities,
            )
            if item.assignment.executor_member_ids:
                eligible = tuple(
                    member for member in eligible
                    if member.agent_id in item.assignment.executor_member_ids
                )
            elif item.owner_member_id:
                eligible = tuple(
                    member for member in eligible
                    if member.agent_id == item.owner_member_id
                )
            elif state.manifest.owner_member_id:
                owner = next((
                    member for member in eligible
                    if member.agent_id == state.manifest.owner_member_id
                ), None)
                if owner is not None:
                    eligible = (owner, *(
                        member for member in eligible
                        if member.agent_id != owner.agent_id
                    ))
            role = state.manifest.role_definition(item.role)
            if role is not None and not role.can_execute:
                eligible = ()
            running: dict[str, int] = {}
            for work_item in state.work_items:
                if work_item.status in {
                    TeamWorkItemStatus.RUNNING,
                    TeamWorkItemStatus.WAITING,
                } and work_item.owner_member_id:
                    running[work_item.owner_member_id] = (
                        running.get(work_item.owner_member_id, 0) + 1)
            eligible = tuple(
                member for member in eligible
                if self.preflight(
                    state.manifest.team_id,
                    item.work_item_id,
                    member.agent_id,
                ).allowed
            )
            with_capacity = tuple(
                member for member in eligible
                if running.get(member.agent_id, 0) < member.max_concurrency
            )
            if self.dynamic_router is None:
                return (
                    next(iter(with_capacity), None),
                    None,
                )
            raw_proposal = item.metadata.get("routing_proposal")
            proposal = TeamRoutingProposal.from_mapping(
                raw_proposal if isinstance(raw_proposal, Mapping) else None)
            decision = self.dynamic_router.select(
                with_capacity,
                item,
                proposal=proposal,
                tenant_id=str(state.manifest.metadata.get("tenant_id") or ""),
                workspace_id=str(item.metadata.get("workspace_id") or ""),
            )
            selected = next((
                member for member in with_capacity
                if member.agent_id == decision.selected_member_id
            ), None)
            return selected, decision


        def _replacement_member_id(
            self,
            state: TeamState,
            item: TeamWorkItem,
            leaving_member_id: str,
        ) -> str:
            candidates = [
                member for member in state.manifest.eligible_members(
                    role=item.role,
                    capabilities=item.required_capabilities,
                )
                if member.agent_id != leaving_member_id
            ]
            explicit = [
                member for member in candidates
                if member.agent_id in item.assignment.executor_member_ids
            ]
            selected = explicit or candidates
            return selected[0].agent_id if selected else ""


        @staticmethod
        def _validate_member_roles(
            manifest: TeamManifest,
            role_ids: Sequence[str],
        ) -> None:
            defined = {item.role_id for item in manifest.roles}
            if defined:
                missing = set(role_ids) - defined
                if missing:
                    raise ValueError(
                        f"Team roles 未定义: {missing}")
