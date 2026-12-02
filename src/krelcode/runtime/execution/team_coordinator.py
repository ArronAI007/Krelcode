"""Deterministic durable coordination for Agent teams."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence

from ...contracts.runtime import (
    RuntimeTask,
    RuntimeTaskExecutorPort,
    RuntimeTaskHandle,
    RuntimeTaskRuntimePort,
    RuntimeTaskStatus,
)
from ...contracts.communication import (
    CommunicationContract,
    CommunicationNegotiation,
    TransportDisposition,
    negotiate_communication_contract,
)
from ...contracts.team_governance import (
    TeamSpanLink,
    TeamTraceContext,
)
from ...contracts.plan import PlanRevision
from ...contracts.delegation_primitives import DelegationKnownContext
from ...contracts.team import (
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
from ...storage.team_store import LocalTeamStore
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


@dataclass(frozen=True)
class TeamRuntimeSubmission:
    task: RuntimeTask
    executor: RuntimeTaskExecutorPort
    session_id: str = ""
    workspace_ref: str = ""
    environment_ref: str = ""
    remote_task_id: str = ""
    communication_contract: CommunicationContract | None = None
    communication_negotiation: CommunicationNegotiation | None = None


class TeamSubmissionFactoryPort(Protocol):
    def build(
        self,
        manifest: TeamManifest,
        work_item: TeamWorkItem,
        member: TeamMember,
        team_state: TeamState,
    ) -> TeamRuntimeSubmission: ...


class TeamMessageTransportPort(Protocol):
    async def send(
        self,
        message: TeamMessage,
    ) -> str | TeamMessageTransportReceipt: ...


class TeamMemberAdapterRegistryPort(Protocol):
    def get(self, adapter_id: str) -> object | None: ...


class TeamArtifactPublisherPort(Protocol):
    def publish(
        self,
        *,
        team_id: str,
        work_item: TeamWorkItem,
        member: TeamMember,
        path: Path,
        source_scope: str = "",
    ) -> TeamArtifactDelivery: ...


@dataclass(frozen=True)
class MemberPreflightResult:
    allowed: bool
    reasons: tuple[str, ...] = ()
    adapter_id: str = ""
    probe_id: str = ""


class NoEligibleTeamMember(RuntimeError):
    pass


class TeamCoordinator:
    """Assign, recover, reassign and accept durable team work."""

    def __init__(
        self,
        store: LocalTeamStore,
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

    def state(self, team_id: str) -> TeamState:
        state = self.store.get(team_id)
        if state is None:
            raise KeyError(f"未知 Team: {team_id}")
        return state

    def topology(self, team_id: str) -> TeamTopology:
        return TeamTopology(self.state(team_id).manifest.topology)

    def metrics(
        self,
        team_id: str,
        *,
        now: float | None = None,
    ) -> TeamMetricsReport:
        return build_team_metrics(self.state(team_id), now=now)

    def project_observability(
        self,
        team_id: str,
        payload: Mapping[str, object],
        *,
        event_id: str,
        high_risk: bool = False,
        access_roles: Sequence[str] = (),
    ) -> TeamObservabilityRecord:
        state = self.state(team_id)
        return TeamObservationProjector(
            state.manifest.observability_policy,
        ).project(
            payload,
            event_id=event_id,
            high_risk=high_risk,
            access_roles=access_roles,
        )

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
                            self._work_item_state_ref(item)
                            if item is not None else ""),
                        artifact_refs=(
                            tuple(binding.artifact_id
                                  for binding in item.current_outputs)
                            if item is not None else ()),
                        revision_ids=(
                            self._work_item_revision_ids(item)
                            if item is not None else ()),
                        visibility=TeamMessageVisibility.WORK_ITEM,
                        visible_member_ids=(
                            *self._work_item_participants(
                                value, finding.work_item_id),
                            value.manifest.owner_member_id,
                        ),
                        deduplication_key=(
                            f"conflict:{conflict.conflict_id}"),
                        trace_context=TeamCoordinator._item_trace_context(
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
                        self._work_item_state_ref(item)
                        if item is not None else ""),
                    artifact_refs=(
                        tuple(binding.artifact_id
                              for binding in item.current_outputs)
                        if item is not None else ()),
                    revision_ids=(
                        self._work_item_revision_ids(item)
                        if item is not None else ()),
                    visibility=TeamMessageVisibility.WORK_ITEM,
                    visible_member_ids=(
                        *self._work_item_participants(
                            value, work_item_id),
                        value.manifest.owner_member_id,
                        conflict.escalation_target,
                    ),
                    deduplication_key=f"conflict:{conflict.conflict_id}",
                    trace_context=self._item_trace_context(item),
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
                        self._work_item_state_ref(work_item)
                        if work_item is not None else ""),
                    artifact_refs=(
                        tuple(binding.artifact_id
                              for binding in work_item.current_outputs)
                        if work_item is not None else ()),
                    revision_ids=(
                        self._work_item_revision_ids(work_item)
                        if work_item is not None else ()),
                    visibility=TeamMessageVisibility.WORK_ITEM,
                    visible_member_ids=(target,),
                    deduplication_key=(
                        f"escalation:{target_conflict.conflict_id}"),
                    trace_context=self._item_trace_context(work_item),
                ),
            )

        return self.store.mutate(team_id, apply)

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

    def queue_message(self, message: TeamMessage) -> TeamMessage:
        state = self.state(message.team_id)
        self._validate_message_visibility(state, message)
        self.store.mutate(
            message.team_id,
            lambda value: self._append_message(value, message),
        )
        return message

    def message_visible_to(
        self,
        team_id: str,
        message_id: str,
        member_id: str,
    ) -> bool:
        state = self.state(team_id)
        message = next((
            item for item in state.messages
            if item.message_id == message_id
        ), None)
        if message is None:
            return False
        return self._member_can_see_message(
            state, message, member_id)

    async def deliver_pending(
        self,
        team_id: str,
        transport: TeamMessageTransportPort,
        *,
        now: float | None = None,
        max_attempts: int = 3,
        backoff_seconds: float = 1.0,
    ) -> tuple[str, ...]:
        state = self.state(team_id)
        current = time.time() if now is None else float(now)
        delivered: list[str] = []
        for message in state.messages:
            if not message.pending:
                continue
            if message.retry_at and message.retry_at > current:
                continue

            def begin(value: TeamState) -> TeamState:
                return replace(
                    value,
                    messages=tuple(
                        item.begin_delivery()
                        if item.message_id == message.message_id else item
                        for item in value.messages
                    ),
                    updated_at=time.time(),
                )

            state = self.store.mutate(team_id, begin)
            attempted = next(
                item for item in state.messages
                if item.message_id == message.message_id)
            try:
                response = await transport.send(attempted)
                receipt = (
                    response
                    if isinstance(response, TeamMessageTransportReceipt)
                    else TeamMessageTransportReceipt(
                        receipt_id=response,
                        disposition=TransportDisposition.DELIVERED,
                    )
                )
                disposition = TransportDisposition(receipt.disposition)
            except Exception as exc:
                retry_at = (
                    current
                    + max(0.0, float(backoff_seconds))
                    * (2 ** max(0, attempted.delivery_attempt - 1))
                )

                def mark_failed(value: TeamState) -> TeamState:
                    return replace(
                        value,
                        messages=tuple(
                            item.mark_delivery_failed(
                                f"{type(exc).__name__}: {exc}",
                                retry_at=retry_at,
                                max_attempts=max_attempts,
                            )
                            if item.message_id == message.message_id else item
                            for item in value.messages
                        ),
                        updated_at=time.time(),
                    )

                state = self.store.mutate(team_id, mark_failed)
                continue
            if disposition in {
                TransportDisposition.THROTTLED,
                TransportDisposition.ACCEPTED,
                TransportDisposition.UNKNOWN,
            }:
                suggested = receipt.backpressure.retry_after_seconds
                retry_at = current + (
                    suggested
                    if suggested > 0.0
                    else max(0.0, float(backoff_seconds))
                    * (2 ** max(
                        0, attempted.delivery_attempt - 1))
                )

                def mark_backpressure(value: TeamState) -> TeamState:
                    return replace(
                        value,
                        messages=tuple(
                            item.mark_delivery_failed(
                                (
                                    f"delivery_{disposition.value}:"
                                    f"{receipt.backpressure.reason_code}"
                                ),
                                retry_at=retry_at,
                                max_attempts=max_attempts,
                                receipt=receipt,
                            )
                            if item.message_id == message.message_id else item
                            for item in value.messages
                        ),
                        updated_at=time.time(),
                    )

                state = self.store.mutate(team_id, mark_backpressure)
                continue
            if disposition is TransportDisposition.REJECTED:
                def mark_rejected(value: TeamState) -> TeamState:
                    return replace(
                        value,
                        messages=tuple(
                            item.mark_delivery_rejected(
                                (
                                    "delivery_rejected:"
                                    f"{receipt.backpressure.reason_code}"
                                ),
                                receipt=receipt,
                            )
                            if item.message_id == message.message_id else item
                            for item in value.messages
                        ),
                        updated_at=time.time(),
                    )

                self.store.mutate(team_id, mark_rejected)
                continue
            delivered.append(message.message_id)

            def mark_delivered(value: TeamState) -> TeamState:
                return replace(
                    value,
                    messages=tuple(
                        item.mark_delivered(
                            receipt, now=current)
                        if item.message_id == message.message_id else item
                        for item in value.messages
                    ),
                    updated_at=time.time(),
                )

            state = self.store.mutate(
                team_id,
                mark_delivered,
            )
        return tuple(delivered)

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

    def _validate_message_visibility(
        self,
        state: TeamState,
        message: TeamMessage,
    ) -> None:
        visibility = TeamMessageVisibility(message.visibility)
        if visibility is TeamMessageVisibility.TEAM:
            return
        if visibility is TeamMessageVisibility.WORK_ITEM:
            item = state.work_item(message.work_item_id)
            if item is None:
                raise ValueError(
                    f"消息 WorkItem 不存在: {message.work_item_id}")
        elif visibility is TeamMessageVisibility.PARTICIPANTS:
            if not message.visible_member_ids:
                raise ValueError("participants visibility 需要成员列表")
        elif visibility is TeamMessageVisibility.INTERFACE:
            interface = state.interface(message.interface_id)
            if interface is None or not interface.can_message:
                raise PermissionError("TeamInterface 不允许消息")
        if not self._member_can_see_message(
            state, message, message.recipient_member_id
        ):
            raise PermissionError(
                f"{message.recipient_member_id} 不可见该消息")

    def _member_can_see_message(
        self,
        state: TeamState,
        message: TeamMessage,
        member_id: str,
    ) -> bool:
        visibility = TeamMessageVisibility(message.visibility)
        if visibility is TeamMessageVisibility.TEAM:
            return True
        if visibility is TeamMessageVisibility.PARTICIPANTS:
            return member_id in message.visible_member_ids
        if visibility is TeamMessageVisibility.INTERFACE:
            interface = state.interface(message.interface_id)
            return (
                interface is not None
                and interface.can_message
                and interface.includes(member_id)
            )
        if visibility is TeamMessageVisibility.WORK_ITEM:
            item = state.work_item(message.work_item_id)
            if item is None:
                return False
            visible = {
                *item.assignment.participants,
                item.owner_member_id,
                *message.visible_member_ids,
            }
            return member_id in visible
        return False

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
    def _work_item_participants(
        state: TeamState,
        work_item_id: str,
    ) -> tuple[str, ...]:
        item = state.work_item(work_item_id)
        return item.assignment.participants if item is not None else ()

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
                    state_ref=self._work_item_state_ref(updated_item),
                    artifact_refs=tuple(
                        binding.artifact_id
                        for binding in updated_item.current_outputs),
                    revision_ids=self._work_item_revision_ids(updated_item),
                    visibility=TeamMessageVisibility.WORK_ITEM,
                    visible_member_ids=(
                        *item.assignment.participants,
                        conflict.escalation_target,
                    ),
                    deduplication_key=(
                        f"no-member:{item.work_item_id}"),
                    trace_context=self._item_trace_context(item),
                ),
            )

        self.store.mutate(state.manifest.team_id, apply)

    @staticmethod
    def _replace_item(
        state: TeamState,
        item: TeamWorkItem,
    ) -> TeamState:
        return state.replace_work_item(item)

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
            state_ref=TeamCoordinator._work_item_state_ref(item),
            artifact_refs=tuple(
                binding.artifact_id for binding in item.current_outputs),
            revision_ids=TeamCoordinator._work_item_revision_ids(item),
            visibility=TeamMessageVisibility.WORK_ITEM,
            visible_member_ids=(
                *item.assignment.participants,
                member.agent_id,
            ),
            deduplication_key=(
                f"assignment:{item.work_item_id}:{item.attempts}"),
            trace_context=TeamCoordinator._item_trace_context(item),
        )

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

    @staticmethod
    def _append_message(
        state: TeamState,
        message: TeamMessage,
    ) -> TeamState:
        if message.deduplication_key and any(
            item.deduplication_key == message.deduplication_key
            for item in state.messages
        ):
            return state
        return replace(
            state,
            messages=(*state.messages, message),
            updated_at=time.time(),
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


__all__ = [
    "MemberPreflightResult",
    "NoEligibleTeamMember",
    "TeamCoordinator",
    "TeamMessageTransportPort",
    "TeamRuntimeSubmission",
    "TeamSubmissionFactoryPort",
    "TemplateTeamSubmissionFactory",
]
