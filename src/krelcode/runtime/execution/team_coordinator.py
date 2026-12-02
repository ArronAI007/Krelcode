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
from ...contracts.team import (
    TeamCompletionProjection,
    TeamConflict,
    TeamConflictStatus,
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
    TeamRoleDefinition,
    WorkItemAssignment,
    WorkItemReview,
    TopologySelectionContext,
)
from ...storage.team_store import LocalTeamStore
from .team_topology import TeamTopologyPolicy


@dataclass(frozen=True)
class TeamRuntimeSubmission:
    task: RuntimeTask
    executor: RuntimeTaskExecutorPort
    session_id: str = ""
    workspace_ref: str = ""
    environment_ref: str = ""
    remote_task_id: str = ""


class TeamSubmissionFactoryPort(Protocol):
    def build(
        self,
        manifest: TeamManifest,
        work_item: TeamWorkItem,
        member: TeamMember,
        team_state: TeamState,
    ) -> TeamRuntimeSubmission: ...


class TeamMessageTransportPort(Protocol):
    async def send(self, message: TeamMessage) -> str: ...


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
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.submission_factory = submission_factory
        self.adapter_registry = adapter_registry
        self.binding_stale_after_seconds = max(
            1.0, float(binding_stale_after_seconds))
        self.topology_policy = topology_policy or TeamTopologyPolicy()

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

        def apply(value: TeamState) -> TeamState:
            current = value.work_item(work_item_id)
            if current is None:
                return value
            updated = current.advance(
                status=current.status,
                artifact_refs=(
                    *current.artifact_refs, delivery.artifact_id),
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
        updated = item.advance(
            status=item.status,
            review=review,
        )
        return self.store.mutate(
            team_id,
            lambda value: self._replace_item(value, updated),
        )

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
            )
            if current.status is not TeamWorkItemStatus.PENDING and not recoverable:
                continue
            if not set(current.depends_on).issubset(completed):
                continue
            member = self._choose_member(state, current)
            if member is None:
                self._escalate_no_member(state, current)
                continue
            reservation = current.advance(
                status=TeamWorkItemStatus.RUNNING,
                owner_member_id=member.agent_id,
                runtime_task_id="",
                increment_attempt=True,
            )
            assigned = self.store.mutate(
                team_id,
                lambda value: self._replace_item(value, reservation),
            )
            try:
                adapter = (
                    self.adapter_registry.get(member.adapter_id)
                    if self.adapter_registry is not None
                    and member.adapter_id else None)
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
                self.store.mutate(
                    team_id,
                    lambda value: self._replace_item(
                        value,
                        reservation.advance(
                            status=TeamWorkItemStatus.FAILED,
                            result_ref=f"dispatch_error:{type(exc).__name__}: {exc}",
                        ),
                    ),
                )
                continue
            updated = reservation.advance(
                status=TeamWorkItemStatus.RUNNING,
                runtime_task_id=handle.task_id,
            )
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
        updates: list[TeamWorkItem] = []
        for item in state.work_items:
            if not item.runtime_task_id:
                continue
            try:
                runtime_state = self.runtime.inspect(item.runtime_task_id)
            except KeyError:
                updates.append(item.advance(
                    status=TeamWorkItemStatus.FAILED,
                    result_ref="runtime_task_missing",
                ))
                continue
            status = runtime_state.status
            if status is RuntimeTaskStatus.COMPLETED:
                updates.append(item.advance(
                    status=TeamWorkItemStatus.COMPLETED,
                    result_ref=(
                        runtime_state.result.uri
                        if runtime_state.result is not None else ""),
                    artifact_refs=runtime_state.artifact_refs,
                    evidence_refs=runtime_state.evidence_refs,
                ))
            elif status in {
                RuntimeTaskStatus.FAILED,
                RuntimeTaskStatus.CANCELLED,
                RuntimeTaskStatus.TIMED_OUT,
                RuntimeTaskStatus.INTERRUPTED,
            }:
                updates.append(item.advance(
                    status=TeamWorkItemStatus.FAILED,
                    result_ref=runtime_state.error or status.value,
                ))
            elif status in {
                RuntimeTaskStatus.WAITING,
                RuntimeTaskStatus.WAITING_STORAGE,
                RuntimeTaskStatus.PAUSED,
            }:
                updates.append(item.advance(
                    status=TeamWorkItemStatus.WAITING))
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
        team_status = (
            TeamStatus.COMPLETED
            if state.status is TeamStatus.COMPLETED
            else TeamStatus.ACTIVE
            if all(
                item.status is TeamWorkItemStatus.COMPLETED
                for item in state.work_items)
            else TeamStatus.WAITING
            if any(
                item.status in {
                    TeamWorkItemStatus.RUNNING,
                    TeamWorkItemStatus.WAITING,
                }
                for item in state.work_items)
            else TeamStatus.BLOCKED
        )
        return self.store.mutate(
            team_id,
            lambda value: replace(
                value, status=team_status, updated_at=time.time()),
        )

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
        handoff = TeamHandoff(
            handoff_id="",
            work_item_id=work_item_id,
            from_member_id=old_owner,
            to_member_id=member_id,
            reason=reason,
            known_state=known_state or {},
            artifact_refs=item.artifact_refs,
            recovery_checkpoint_id=checkpoint_id,
        )
        updated = item.advance(
            status=TeamWorkItemStatus.READY,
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
        )

        def apply(value: TeamState) -> TeamState:
            value = self._replace_item(value, updated)
            return self._append_message(
                value,
                TeamMessage(
                    message_id="",
                    team_id=team_id,
                    sender_member_id=old_owner,
                    recipient_member_id=member_id,
                    kind=TeamMessageKind.HANDOFF,
                    payload=handoff.to_dict(),
                    work_item_id=updated.work_item_id,
                    visibility=TeamMessageVisibility.WORK_ITEM,
                    visible_member_ids=(
                        *updated.assignment.participants,
                        updated.owner_member_id,
                    ),
                    deduplication_key=f"handoff:{handoff.handoff_id}",
                ),
            )

        self.store.mutate(team_id, apply)
        return updated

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
            state = self.store.mutate(
                team_id,
                lambda value: self._append_message(
                    value.add_conflict(conflict),
                    TeamMessage(
                        message_id="",
                        team_id=team_id,
                        sender_member_id=finding.author_member_id,
                        recipient_member_id=(
                            value.manifest.owner_member_id),
                        kind=TeamMessageKind.CONFLICT,
                        payload=conflict.to_dict(),
                        work_item_id=finding.work_item_id,
                        visibility=TeamMessageVisibility.WORK_ITEM,
                        visible_member_ids=(
                            *self._work_item_participants(
                                value, finding.work_item_id),
                            value.manifest.owner_member_id,
                        ),
                        deduplication_key=(
                            f"conflict:{conflict.conflict_id}"),
                    ),
                ),
            )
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
        return self.store.mutate(
            team_id,
            lambda value: self._append_message(
                value.add_conflict(conflict),
                TeamMessage(
                    message_id="",
                    team_id=team_id,
                    sender_member_id=conflict.owner_member_id,
                    recipient_member_id=(
                        conflict.escalation_target
                        or value.manifest.owner_member_id),
                    kind=TeamMessageKind.CONFLICT,
                    payload=conflict.to_dict(),
                    work_item_id=(
                        conflict.work_item_ids[0]
                        if conflict.work_item_ids else ""),
                    visibility=TeamMessageVisibility.WORK_ITEM,
                    visible_member_ids=(
                        *self._work_item_participants(
                            value,
                            conflict.work_item_ids[0]
                            if conflict.work_item_ids else "",
                        ),
                        value.manifest.owner_member_id,
                        conflict.escalation_target,
                    ),
                    deduplication_key=f"conflict:{conflict.conflict_id}",
                ),
            ),
        )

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
            for item in value.conflicts:
                if item.conflict_id == conflict_id:
                    target_conflict = item.escalate(target)
                    conflicts.append(target_conflict)
                else:
                    conflicts.append(item)
            updated = replace(
                value, conflicts=tuple(conflicts), updated_at=time.time())
            if target_conflict is None:
                return updated
            return self._append_message(
                updated,
                TeamMessage(
                    message_id="",
                    team_id=team_id,
                    sender_member_id=value.manifest.owner_member_id,
                    recipient_member_id=target,
                    kind=TeamMessageKind.ESCALATION,
                    payload=target_conflict.to_dict(),
                    work_item_id=(
                        target_conflict.work_item_ids[0]
                        if target_conflict.work_item_ids else ""),
                    visibility=TeamMessageVisibility.WORK_ITEM,
                    visible_member_ids=(target,),
                    deduplication_key=(
                        f"escalation:{target_conflict.conflict_id}"),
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
                elif child.status is not TeamStatus.COMPLETED:
                    blockers.append(f"subteam_incomplete:{subteam_id}")
                elif not child.accepted_by:
                    blockers.append(
                        f"subteam_acceptance_missing:{subteam_id}")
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
                status=TeamStatus.COMPLETED,
                accepted_by=actor_id,
                accepted_at=time.time(),
                acceptance_evidence=tuple(evidence_refs),
                updated_at=time.time(),
            ),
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
    ) -> tuple[str, ...]:
        state = self.state(team_id)
        delivered: list[str] = []
        for message in state.messages:
            if not message.pending:
                continue
            await transport.send(message)
            delivered.append(message.message_id)

            def mark_delivered(value: TeamState) -> TeamState:
                return replace(
                    value,
                    messages=tuple(
                        item.mark_delivered()
                        if item.message_id == message.message_id else item
                        for item in value.messages
                    ),
                    updated_at=time.time(),
                )

            self.store.mutate(
                team_id,
                mark_delivered,
            )
        return tuple(delivered)

    def _choose_member(
        self,
        state: TeamState,
        item: TeamWorkItem,
    ) -> TeamMember | None:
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
        return next((
            member for member in eligible
            if running.get(member.agent_id, 0) < member.max_concurrency
        ), None)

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
                    payload=conflict.to_dict(),
                    work_item_id=item.work_item_id,
                    visibility=TeamMessageVisibility.WORK_ITEM,
                    visible_member_ids=(
                        *item.assignment.participants,
                        conflict.escalation_target,
                    ),
                    deduplication_key=(
                        f"no-member:{item.work_item_id}"),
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
            payload=item.to_dict(),
            work_item_id=item.work_item_id,
            visibility=TeamMessageVisibility.WORK_ITEM,
            visible_member_ids=(
                *item.assignment.participants,
                member.agent_id,
            ),
            deduplication_key=(
                f"assignment:{item.work_item_id}:{item.attempts}"),
        )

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
        del team_state
        task_id = (
            f"team:{manifest.team_id}:{work_item.work_item_id}:"
            f"{member.agent_id}"
        )
        application = replace(
            self.template.application,
            goal=work_item.objective,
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
                f"{member.agent_id}:{work_item.attempts}"
            ),
            parent_task_id=manifest.team_id,
            root_task_id=manifest.team_id,
            executor=member.agent_id,
            tool_allowlist=(
                member.allowed_tools
                if member.allowed_tools
                else self.template.tool_allowlist),
            message=work_item.objective,
            application=application,
            metadata={
                **dict(self.template.metadata),
                "team_id": manifest.team_id,
                "team_member_id": member.agent_id,
                "team_role": member.role,
                "team_work_item_id": work_item.work_item_id,
                "team_permission_mode": member.permission_mode,
                "team_mcp_servers": list(member.mcp_servers),
            },
        )
        return TeamRuntimeSubmission(
            task=task,
            executor=self.executor_for(member),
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
