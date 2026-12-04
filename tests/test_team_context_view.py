"""Member-scoped Team context, typed handoff and reference-only messages."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.agent.context.context_request import (
    ContextRequest,
    resolve_team_context,
)
from krelcode.agent.context.team_context_source import (
    TeamContextSource,
    render_team_context,
)
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.delegation_primitives import DelegationKnownContext
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.team import (
    TeamContextView,
    TeamHandoff,
    TeamManifest,
    TeamMember,
    TeamMessage,
    TeamMessageDeliveryStatus,
    TeamMessageKind,
    TeamMessageVisibility,
    TeamState,
    TeamWorkItem,
    WorkItemBlocker,
    WorkItemInputArtifactBinding,
    WorkItemOutputArtifactBinding,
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


class RetryTransport:
    def __init__(self, *, failures: int) -> None:
        self.failures = failures
        self.attempts = 0

    async def send(self, message: TeamMessage) -> str:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise ConnectionError("transport offline")
        return f"receipt:{message.message_id}"


def _template() -> RuntimeTask:
    return RuntimeTask(
        task_id="template",
        turn_id="template",
        message="team context template",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="team context template",
        ),
    )


def _manifest() -> TeamManifest:
    return TeamManifest(
        team_id="team-1",
        objective="ship a verified patch",
        owner_member_id="lead",
        constraints=("do not deploy",),
        acceptance_criteria=("tests pass against the current patch",),
        members=(
            TeamMember(
                agent_id="lead",
                role="implementation",
                capabilities=("code",),
            ),
            TeamMember(
                agent_id="coder",
                role="implementation",
                capabilities=("code",),
                allowed_tools=("read_file", "run_tests"),
            ),
        ),
    )


def _binding(
    artifact_id: str,
    *,
    role: str,
    current: bool,
) -> WorkItemOutputArtifactBinding:
    return WorkItemOutputArtifactBinding(
        binding_id=f"binding-{artifact_id}",
        role=role,
        artifact_id=artifact_id,
        digest=f"sha256:{artifact_id}",
        version_group_id="patch-lineage",
        current=current,
        run_id="run-change",
    )


def _state() -> TeamState:
    patch_v1 = _binding("patch-v1", role="patch", current=False)
    patch_v2 = _binding("patch-v2", role="patch", current=True)
    stale_handoff_patch = _binding(
        "patch-old", role="patch", current=True)
    test_report = _binding(
        "test-report-v2", role="test_report", current=True)
    handoff = TeamHandoff(
        handoff_id="handoff-1",
        work_item_id="verify",
        from_member_id="lead",
        to_member_id="coder",
        reason="continue verification",
        known_context=DelegationKnownContext(
            facts=("patch-v2 is current",),
            assumptions=("test environment is available",),
            decisions=("do not reuse patch-v1",),
            completed_work=("implementation run completed",),
            attempted=("patch-v1 failed the old test selection",),
        ),
        artifact_refs=("patch-v2", "patch-old"),
        output_bindings=(patch_v2, stale_handoff_patch),
        source_run_id="run-change",
    )
    blocker = WorkItemBlocker(
        blocker_id="approval-1",
        work_item_id="verify",
        kind="approval",
        reason="security approval pending",
        required_condition="security reviewer approves patch-v2",
    )
    return TeamState(
        manifest=_manifest(),
        work_items=(
            TeamWorkItem(
                work_item_id="change",
                objective="implement the patch",
                role="implementation",
                required_capabilities=("code",),
                owner_member_id="lead",
                status="completed",
                result_ref="run-change",
                artifact_refs=("patch-v1", "patch-v2", "test-report-v2"),
                output_bindings=(patch_v1, patch_v2, test_report),
                runs=(),
            ),
            TeamWorkItem(
                work_item_id="verify",
                objective="verify the current patch",
                role="implementation",
                required_capabilities=("code",),
                depends_on=("change",),
                owner_member_id="coder",
                status="waiting",
                input_bindings=(
                    WorkItemInputArtifactBinding(
                        binding_id="input-patch-v2",
                        name="patch",
                        artifact_id="patch-v2",
                        digest="sha256:patch-v2",
                        version_group_id="patch-lineage",
                    ),
                ),
                blockers=(blocker,),
                handoffs=(handoff,),
            ),
            TeamWorkItem(
                work_item_id="unrelated",
                objective="write an unrelated report",
                role="implementation",
                required_capabilities=("code",),
                owner_member_id="lead",
                status="pending",
            ),
        ),
    )


def test_context_view_selects_only_current_member_work_item_and_artifacts(
    tmp_path: Path,
) -> None:
    state = _state()
    view = TeamContextView.from_state(
        state,
        member_id="coder",
        work_item_id="verify",
    )

    assert view.team_objective == "ship a verified patch"
    assert view.work_objective == "verify the current patch"
    assert tuple(item.work_item_id for item in view.dependencies) == (
        "change",)
    assert tuple(
        binding.artifact_id
        for binding in view.dependencies[0].output_bindings
    ) == ("patch-v2", "test-report-v2")
    assert "write an unrelated report" not in render_team_context(view)
    assert 'artifact_id="patch-v1"' not in render_team_context(view)
    assert view.input_bindings[0].artifact_id == "patch-v2"
    assert view.handoff is not None
    assert view.handoff.known_context.facts == ("patch-v2 is current",)
    assert view.handoff.artifact_refs == ("patch-v2",)
    assert tuple(
        item.artifact_id for item in view.handoff.output_bindings
    ) == ("patch-v2",)
    assert view.blockers[0].required_condition == (
        "security reviewer approves patch-v2")

    restored = TeamContextView.from_dict(view.to_dict())
    assert restored == view
    tampered = view.to_dict()
    tampered["team_objective"] = "tampered objective"
    with pytest.raises(ValueError, match="digest"):
        TeamContextView.from_dict(tampered)

    layer = TeamContextSource().collect(ContextRequest(
        turn_id="turn-1",
        step=0,
        history=(),
        workspace_root=tmp_path,
        team_context=view,
    ))[0]
    assert layer.trust == "contextual"
    assert layer.category == "runtime"
    assert layer.permission_basis.startswith("team-membership")
    assert "<team_context" in layer.content
    assert "patch-v2" in layer.content
    assert "team.history" in layer.content


def test_team_submission_embeds_member_specific_context_view(
    tmp_path: Path,
) -> None:
    state = _state()
    factory = TemplateTeamSubmissionFactory(
        _template(), lambda member: ImmediateExecutor())
    submission = factory.build(
        state.manifest,
        state.work_item("change"),
        state.manifest.member("lead"),
        state,
    )
    raw = submission.task.application.metadata["team_context_view"]
    assert isinstance(raw, dict)
    assert raw["team_id"] == "team-1"
    assert raw["member_id"] == "lead"
    assert raw["work_item_id"] == "change"
    assert raw["work_objective"] == "implement the patch"
    resolved = resolve_team_context(submission.task.application)
    assert resolved is not None
    assert resolved.member_id == "lead"
    assert submission.task.metadata["team_work_item_id"] == "change"
    assert tmp_path.exists()


def test_reassignment_builds_typed_handoff_and_reference_messages(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = TeamCoordinator(
            LocalTeamStore(tmp_path / "teams.json"),
            LocalTaskRuntime(),
            TemplateTeamSubmissionFactory(
                _template(), lambda member: ImmediateExecutor()),
        )
        coordinator.create_team(
            _manifest(),
            (TeamWorkItem(
                work_item_id="change",
                objective="implement the patch",
                role="implementation",
                required_capabilities=("code",),
            ),),
        )
        handles = coordinator.dispatch_ready("team-1")
        await handles[0].wait()
        state = coordinator.sync("team-1")
        assignment = next(
            item for item in state.messages
            if item.kind.value == "task_assignment")
        assert set(assignment.payload) == {
            "event", "work_item_id", "run_id"}
        assert assignment.state_ref.startswith("team-state:work-item:change@")
        assert "runs" not in assignment.payload
        assert "objective" not in assignment.payload

        item = state.work_item("change")
        assert item is not None
        run = item.run()
        assert run is not None
        output = WorkItemOutputArtifactBinding(
            binding_id="current-patch",
            role="patch",
            artifact_id="patch-v2",
            digest="sha256:patch-v2",
            version_group_id="patch-lineage",
            run_id=run.run_id,
        )
        coordinator.store.mutate(
            "team-1",
            lambda value: value.replace_work_item(
                value.work_item("change").advance(
                    status="completed",
                    output_bindings=(output,),
                )),
        )
        reassigned = await coordinator.reassign(
            "team-1",
            "change",
            member_id="coder",
            reason="move verification",
            known_state={
                "facts": ["patch-v2 passed unit tests"],
                "decisions": ["keep the current API"],
            },
        )
        handoff = reassigned.handoffs[-1]
        assert handoff.known_context.facts == (
            "patch-v2 passed unit tests",)
        assert handoff.known_context.decisions == (
            "keep the current API",)
        assert any(
            value.startswith("patch:patch-v2")
            for value in handoff.known_context.completed_work
        )
        assert handoff.artifact_refs == ("patch-v2",)
        assert handoff.output_bindings[0].artifact_id == "patch-v2"
        assert handoff.source_run_id == run.run_id

        handoff_message = coordinator.state("team-1").messages[-1]
        assert handoff_message.kind.value == "handoff"
        assert set(handoff_message.payload) == {
            "event", "handoff_id", "source_run_id"}
        assert handoff_message.artifact_refs == ("patch-v2",)
        assert "known_context" not in handoff_message.payload

    asyncio.run(scenario())


def test_message_delivery_retries_and_acks_with_structured_receipt(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = TeamCoordinator(
            LocalTeamStore(tmp_path / "teams.json"),
            LocalTaskRuntime(),
            TemplateTeamSubmissionFactory(
                _template(), lambda member: ImmediateExecutor()),
        )
        coordinator.create_team(
            _manifest(),
            (TeamWorkItem(
                work_item_id="change",
                objective="change code",
                role="implementation",
                required_capabilities=("code",),
            ),),
        )
        coordinator.queue_message(TeamMessage(
            message_id="message-1",
            team_id="team-1",
            sender_member_id="lead",
            recipient_member_id="coder",
            kind=TeamMessageKind.STATUS,
            visibility=TeamMessageVisibility.TEAM,
        ))
        retry = RetryTransport(failures=1)
        assert await coordinator.deliver_pending(
            "team-1", retry, now=10.0, backoff_seconds=5.0) == ()
        message = coordinator.state("team-1").messages[0]
        assert message.delivery_status is TeamMessageDeliveryStatus.RETRY_WAIT
        assert message.delivery_attempt == 1
        assert message.retry_at == 15.0
        assert "ConnectionError" in message.last_error

        delivered = await coordinator.deliver_pending(
            "team-1", retry, now=15.0)
        assert delivered == ("message-1",)
        message = coordinator.state("team-1").messages[0]
        assert message.delivery_status is TeamMessageDeliveryStatus.DELIVERED
        assert message.delivery_attempt == 2
        assert message.transport_receipt_id == "receipt:message-1"
        assert message.acknowledged_at == 15.0

    asyncio.run(scenario())


def test_message_delivery_moves_to_dead_letter_after_max_attempts(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = TeamCoordinator(
            LocalTeamStore(tmp_path / "teams.json"),
            LocalTaskRuntime(),
            TemplateTeamSubmissionFactory(
                _template(), lambda member: ImmediateExecutor()),
        )
        coordinator.create_team(
            _manifest(),
            (TeamWorkItem(
                work_item_id="change",
                objective="change code",
                role="implementation",
                required_capabilities=("code",),
            ),),
        )
        coordinator.queue_message(TeamMessage(
            message_id="message-2",
            team_id="team-1",
            sender_member_id="lead",
            recipient_member_id="coder",
            kind=TeamMessageKind.STATUS,
        ))
        transport = RetryTransport(failures=10)
        for current in (0.0, 1.0):
            await coordinator.deliver_pending(
                "team-1",
                transport,
                now=current,
                max_attempts=2,
                backoff_seconds=0.0,
            )
        message = coordinator.state("team-1").messages[0]
        assert message.delivery_status is TeamMessageDeliveryStatus.DEAD_LETTER
        assert message.delivery_attempt == 2
        assert not message.pending

    asyncio.run(scenario())
