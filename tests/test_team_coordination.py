"""Durable team manifests, capability dispatch and governance."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.team import (
    TeamFinding,
    TeamManifest,
    TeamMember,
    TeamMemberKind,
    TeamMessage,
    TeamMessageKind,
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


class RecordingTransport:
    def __init__(self) -> None:
        self.messages: list[TeamMessage] = []

    async def send(self, message: TeamMessage) -> str:
        self.messages.append(message)
        return f"ack:{message.message_id}"


def _template(task_id: str) -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="team template",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="team template",
        ),
    )


def _manifest() -> TeamManifest:
    return TeamManifest(
        team_id="team-1",
        objective="ship a reviewed change",
        owner_member_id="lead",
        final_approver="human",
        acceptance_criteria=("change reviewed",),
        required_evidence=("tests", "review"),
        members=(
            TeamMember(
                agent_id="lead",
                role="implementation",
                capabilities=("code", "review"),
            ),
            TeamMember(
                agent_id="coder-2",
                role="implementation",
                capabilities=("code",),
            ),
            TeamMember(
                agent_id="tester",
                role="verification",
                capabilities=("tests",),
            ),
            TeamMember(
                agent_id="human",
                role="approver",
                kind=TeamMemberKind.HUMAN,
                capabilities=("approval",),
            ),
        ),
    )


def test_team_capability_dispatch_findings_and_acceptance(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(max_concurrency=4)
        store = LocalTeamStore(tmp_path / "teams.json")
        coordinator = TeamCoordinator(
            store,
            runtime,
            TemplateTeamSubmissionFactory(
                _template("template"),
                lambda member: ImmediateExecutor(),
            ),
        )
        coordinator.create_team(
            _manifest(),
            (
                TeamWorkItem(
                    work_item_id="implement",
                    objective="implement the change",
                    role="implementation",
                    required_capabilities=("code",),
                    acceptance_criteria=("patch present",),
                ),
                TeamWorkItem(
                    work_item_id="verify",
                    objective="verify the change",
                    role="verification",
                    required_capabilities=("tests",),
                    depends_on=("implement",),
                    required_evidence=("tests",),
                ),
            ),
        )

        first = coordinator.dispatch_ready("team-1")
        assert len(first) == 1
        await first[0].wait()
        state = coordinator.sync("team-1")
        assert state.work_item("implement").owner_member_id == "lead"
        assert state.work_item("implement").status.value == "completed"

        second = coordinator.dispatch_ready("team-1")
        assert len(second) == 1
        await second[0].wait()
        state = coordinator.sync("team-1")
        assert state.work_item("verify").owner_member_id == "tester"
        assert state.work_item("verify").status.value == "completed"

        transport = RecordingTransport()
        delivered = await coordinator.deliver_pending("team-1", transport)
        assert len(delivered) >= 2
        state = coordinator.state("team-1")
        assert all(not item.pending for item in state.messages)
        assert any(
            item.kind is TeamMessageKind.TASK_ASSIGNMENT
            for item in transport.messages
        )

        projection = coordinator.completion("team-1")
        assert not projection.can_complete
        assert "team_acceptance_missing" in projection.blockers
        finding = TeamFinding(
            finding_id="",
            work_item_id="verify",
            author_member_id="tester",
            severity="critical",
            claim="security review missing",
            blocking=True,
        )
        state = coordinator.add_finding("team-1", finding)
        assert state.open_conflicts
        assert "blocking_findings" in coordinator.completion("team-1").blockers

        stored_finding = state.findings[0]
        conflict = state.open_conflicts[0]
        coordinator.resolve_finding(
            "team-1", stored_finding.finding_id, "review completed")
        coordinator.resolve_conflict(
            "team-1", conflict.conflict_id, "resolved with review")
        accepted = coordinator.accept_team(
            "team-1",
            actor_id="human",
            evidence_refs=("evidence:tests", "evidence:review"),
        )
        assert accepted.status.value == "accepted"

    asyncio.run(scenario())


def test_team_reassignment_persists_handoff_and_owner(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(max_concurrency=2)
        store = LocalTeamStore(tmp_path / "teams.json")

        class MixedFactory(TemplateTeamSubmissionFactory):
            def build(self, manifest, work_item, member, team_state):
                submission = super().build(
                    manifest, work_item, member, team_state)
                executor = (
                    SlowExecutor() if member.agent_id == "lead"
                    else ImmediateExecutor()
                )
                return type(submission)(
                    task=submission.task, executor=executor)

        coordinator = TeamCoordinator(
            store,
            runtime,
            MixedFactory(
                _template("template"),
                lambda member: ImmediateExecutor(),
            ),
        )
        coordinator.create_team(
            _manifest(),
            (TeamWorkItem(
                work_item_id="implement",
                objective="implement",
                role="implementation",
                required_capabilities=("code",),
            ),),
        )
        handles = coordinator.dispatch_ready("team-1")
        await asyncio.sleep(0.05)

        updated = await coordinator.reassign(
            "team-1",
            "implement",
            member_id="coder-2",
            reason="lead unavailable",
            known_state={"decision": "keep patch"},
        )

        assert updated.owner_member_id == "coder-2"
        assert updated.status.value == "ready"
        assert updated.handoffs[-1].from_member_id == "lead"
        assert updated.handoffs[-1].to_member_id == "coder-2"
        assert updated.handoffs[-1].known_state["decision"] == "keep patch"
        restored = LocalTeamStore(tmp_path / "teams.json").get("team-1")
        assert restored is not None
        assert restored.work_item("implement").owner_member_id == "coder-2"
        assert handles

    asyncio.run(scenario())
