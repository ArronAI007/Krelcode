"""Team role, work assignment, review and communication responsibility."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.team import (
    TeamInterface,
    TeamManifest,
    TeamMember,
    TeamMemberKind,
    TeamMessage,
    TeamMessageKind,
    TeamMessageVisibility,
    TeamRoleDefinition,
    WorkItemAssignment,
    WorkItemReview,
    TeamWorkItem,
)
from krelcode.runtime.execution import LocalTaskRuntime
from krelcode.runtime.orchestration.team.team_coordinator import (
    TeamCoordinator,
    TemplateTeamSubmissionFactory,
)
from krelcode.storage.team_store import LocalTeamStore


class ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return f"done:{task.task_id}"


class SlowExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(30)
        return f"late:{task.task_id}"


def _template() -> RuntimeTask:
    return RuntimeTask(
        task_id="template",
        turn_id="template",
        message="responsibility template",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="responsibility template",
        ),
    )


def _roles() -> tuple[TeamRoleDefinition, ...]:
    return (
        TeamRoleDefinition(
            role_id="coder",
            can_execute=True,
        ),
        TeamRoleDefinition(
            role_id="security-reviewer",
            can_execute=False,
            can_review=True,
        ),
        TeamRoleDefinition(
            role_id="approver",
            can_execute=False,
            can_review=True,
            can_accept=True,
        ),
    )


def _members() -> tuple[TeamMember, ...]:
    return (
        TeamMember(
            agent_id="lead",
            role="coordinator",
            capabilities=("code",),
        ),
        TeamMember(
            agent_id="coder",
            role="coder",
            role_ids=("coder",),
            capabilities=("code",),
        ),
        TeamMember(
            agent_id="backup",
            role="coder",
            role_ids=("coder",),
            capabilities=("code",),
        ),
        TeamMember(
            agent_id="reviewer",
            role="security-reviewer",
            role_ids=("security-reviewer",),
            capabilities=("review",),
        ),
        TeamMember(
            agent_id="human",
            role="approver",
            role_ids=("approver",),
            kind=TeamMemberKind.HUMAN,
            capabilities=("approval",),
        ),
        TeamMember(
            agent_id="observer",
            role="observer",
            capabilities=("observe",),
        ),
    )


def _manifest(team_id: str = "team-1") -> TeamManifest:
    return TeamManifest(
        team_id=team_id,
        objective="responsibility test",
        owner_member_id="lead",
        members=_members(),
        roles=_roles(),
    )


def _coordinator(tmp_path: Path, executor=None) -> TeamCoordinator:
    return TeamCoordinator(
        LocalTeamStore(tmp_path / "teams.json"),
        LocalTaskRuntime(max_concurrency=4),
        TemplateTeamSubmissionFactory(
            _template(),
            lambda member: executor or ImmediateExecutor(),
        ),
    )


def test_work_item_review_roles_and_decision_owner_block_completion(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = _coordinator(tmp_path)
        assignment = WorkItemAssignment(
            executor_member_ids=("coder",),
            reviewer_member_ids=("reviewer",),
            observer_member_ids=("observer",),
            decision_owner="human",
            required_review_roles=("security-reviewer",),
        )
        coordinator.create_team(
            _manifest(),
            (TeamWorkItem(
                work_item_id="change",
                objective="change code",
                role="coder",
                required_capabilities=("code",),
                assignment=assignment,
            ),),
        )
        handles = coordinator.dispatch_ready("team-1")
        await handles[0].wait()
        coordinator.sync("team-1")

        blockers = coordinator.completion("team-1").blockers
        assert "review_required:change:security-reviewer" in blockers
        assert "decision_owner_acceptance_missing:change" in blockers

        coordinator.record_review("team-1", WorkItemReview(
            review_id="",
            work_item_id="change",
            reviewer_member_id="reviewer",
            role_id="security-reviewer",
            decision="accepted",
            evidence_refs=("evidence:security",),
        ))
        blockers = coordinator.completion("team-1").blockers
        assert "review_required:change:security-reviewer" not in blockers
        assert "decision_owner_acceptance_missing:change" in blockers

        coordinator.record_review("team-1", WorkItemReview(
            review_id="",
            work_item_id="change",
            reviewer_member_id="human",
            role_id="approver",
            decision="accepted",
            evidence_refs=("evidence:approval",),
        ))
        assert coordinator.completion("team-1").can_complete

    asyncio.run(scenario())


def test_member_leave_records_revision_and_reassigns_active_work(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = _coordinator(tmp_path, SlowExecutor())
        coordinator.create_team(
            _manifest(),
            (TeamWorkItem(
                work_item_id="change",
                objective="change code",
                role="coder",
                required_capabilities=("code",),
                assignment=WorkItemAssignment(
                    executor_member_ids=("coder",),
                    decision_owner="coder",
                ),
            ),),
        )
        handles = coordinator.dispatch_ready("team-1")
        await asyncio.sleep(0.05)
        state = await coordinator.leave_member(
            "team-1",
            "coder",
            actor_id="lead",
            reason="laptop unavailable",
            replacements={"change": "backup"},
        )
        item = state.work_item("change")
        assert item.owner_member_id == "backup"
        assert item.assignment.executor_member_ids == ("backup",)
        assert item.assignment.decision_owner == "backup"
        assert state.manifest.member("coder") is None
        revision = state.latest_membership("coder")
        assert revision is not None
        assert revision.status.value == "left"
        assert state.manifest.version == 2
        assert handles
        await asyncio.gather(*[handle.wait() for handle in handles],
                             return_exceptions=True)

    asyncio.run(scenario())


def test_message_visibility_and_interface_scope(tmp_path: Path) -> None:
    coordinator = _coordinator(tmp_path)
    coordinator.create_team(
        _manifest(),
        (TeamWorkItem(
            work_item_id="change",
            objective="change",
            role="coder",
            required_capabilities=("code",),
            assignment=WorkItemAssignment(
                executor_member_ids=("coder",),
                reviewer_member_ids=("reviewer",),
                observer_member_ids=("observer",),
                decision_owner="human",
            ),
        ),),
    )
    coordinator.register_interface(TeamInterface(
        interface_id="review-interface",
        team_id="team-1",
        name="code review",
        provider_member_ids=("coder",),
        consumer_member_ids=("reviewer",),
        work_item_ids=("change",),
    ))
    message = coordinator.queue_message(TeamMessage(
        message_id="m1",
        team_id="team-1",
        sender_member_id="coder",
        recipient_member_id="reviewer",
        kind=TeamMessageKind.STATUS,
        work_item_id="change",
        visibility=TeamMessageVisibility.WORK_ITEM,
    ))
    assert coordinator.message_visible_to(
        "team-1", message.message_id, "observer")
    assert not coordinator.message_visible_to(
        "team-1", message.message_id, "backup")

    interface_message = coordinator.queue_message(TeamMessage(
        message_id="m2",
        team_id="team-1",
        sender_member_id="coder",
        recipient_member_id="reviewer",
        kind=TeamMessageKind.RESULT,
        interface_id="review-interface",
        visibility=TeamMessageVisibility.INTERFACE,
    ))
    assert coordinator.message_visible_to(
        "team-1", interface_message.message_id, "coder")
    with pytest.raises(PermissionError):
        coordinator.queue_message(TeamMessage(
            message_id="m3",
            team_id="team-1",
            sender_member_id="coder",
            recipient_member_id="backup",
            kind=TeamMessageKind.STATUS,
            interface_id="review-interface",
            visibility=TeamMessageVisibility.INTERFACE,
        ))
