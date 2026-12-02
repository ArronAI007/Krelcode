"""Deterministic durable coordination for Agent teams."""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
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
    TeamMessage,
    TeamMessageKind,
    TeamState,
    TeamStatus,
    TeamWorkItem,
    TeamWorkItemStatus,
)
from ...storage.team_store import LocalTeamStore


@dataclass(frozen=True)
class TeamRuntimeSubmission:
    task: RuntimeTask
    executor: RuntimeTaskExecutorPort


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


class NoEligibleTeamMember(RuntimeError):
    pass


class TeamCoordinator:
    """Assign, recover, reassign and accept durable team work."""

    def __init__(
        self,
        store: LocalTeamStore,
        runtime: RuntimeTaskRuntimePort,
        submission_factory: TeamSubmissionFactoryPort,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.submission_factory = submission_factory

    def create_team(
        self,
        manifest: TeamManifest,
        work_items: Sequence[TeamWorkItem],
    ) -> TeamState:
        existing = self.store.get(manifest.team_id)
        if existing is not None:
            if existing.manifest.digest != manifest.digest:
                raise ValueError("TeamManifest 已存在且内容不同")
            return existing
        state = TeamState(
            manifest=manifest,
            work_items=tuple(work_items),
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
                submission = self.submission_factory.build(
                    assigned.manifest,
                    reservation,
                    member,
                    assigned,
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
            self.store.mutate(
                team_id,
                lambda value: self._append_message(
                    self._replace_item(value, updated),
                    self._assignment_message(
                        value.manifest, updated, member),
                ),
            )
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
        state = self.store.mutate(
            team_id,
            lambda value: replace(
                value,
                work_items=tuple(
                    by_id.get(item.work_item_id, item)
                    for item in value.work_items
                ),
                updated_at=time.time(),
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
            conflict = TeamConflict(
                conflict_id="",
                statement=f"Blocking finding: {finding.claim}",
                work_item_ids=(finding.work_item_id,),
                finding_ids=(finding.finding_id,),
                severity=finding.severity,
                owner_member_id=state.manifest.owner_member_id,
                escalation_target=state.manifest.final_approver,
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
        self.store.mutate(
            message.team_id,
            lambda value: self._append_message(value, message),
        )
        return message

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
        if item.owner_member_id:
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
        running: dict[str, int] = {}
        for work_item in state.work_items:
            if work_item.status in {
                TeamWorkItemStatus.RUNNING,
                TeamWorkItemStatus.WAITING,
            } and work_item.owner_member_id:
                running[work_item.owner_member_id] = (
                    running.get(work_item.owner_member_id, 0) + 1)
        return next((
            member for member in eligible
            if running.get(member.agent_id, 0) < member.max_concurrency
        ), None)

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
    "NoEligibleTeamMember",
    "TeamCoordinator",
    "TeamMessageTransportPort",
    "TeamRuntimeSubmission",
    "TeamSubmissionFactoryPort",
    "TemplateTeamSubmissionFactory",
]
