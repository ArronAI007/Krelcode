"""WorkItem execution history, Artifact validity and team stop rules."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.plan import PlanRevision
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.team import (
    TeamArtifactDelivery,
    TeamManifest,
    TeamMember,
    TeamStatus,
    TeamStopPolicy,
    TeamWorkItem,
    WorkItemBlocker,
    WorkItemInputArtifactBinding,
    WorkItemRunReason,
    WorkItemRunStatus,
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
        await asyncio.sleep(1.0)
        return f"late:{task.task_id}"


class ReassignmentExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        if task.executor == "lead":
            await asyncio.sleep(1.0)
        return f"done:{task.task_id}"


class OnceSlowExecutor(RuntimeTaskExecutorPort):
    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, task: RuntimeTask) -> str:
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(1.0)
        return f"done:{task.task_id}"


class FakePublisher:
    def __init__(self) -> None:
        self.count = 0

    def publish(
        self,
        *,
        team_id: str,
        work_item: TeamWorkItem,
        member: TeamMember,
        path: Path,
        source_scope: str = "",
    ) -> TeamArtifactDelivery:
        del team_id, work_item, member, source_scope
        self.count += 1
        digest = f"sha256:{self.count:064x}"
        return TeamArtifactDelivery(
            delivery_id="",
            team_id="team-1",
            work_item_id="change",
            member_id="coder",
            artifact_id=digest,
            digest=digest,
            uri=digest,
            media_type="text/plain",
            name=path.name,
            size_bytes=1,
        )


def _template() -> RuntimeTask:
    return RuntimeTask(
        task_id="template",
        turn_id="template",
        message="team run template",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="team run template",
        ),
    )


def _manifest(
    *,
    stop_policy: TeamStopPolicy | None = None,
) -> TeamManifest:
    return TeamManifest(
        team_id="team-1",
        objective="track execution",
        owner_member_id="lead",
        final_approver="lead",
        stop_policy=stop_policy or TeamStopPolicy(),
        members=(
            TeamMember(
                agent_id="lead",
                role="coder",
                capabilities=("code",),
            ),
            TeamMember(
                agent_id="backup",
                role="coder",
                capabilities=("code",),
            ),
        ),
    )


def _coordinator(
    tmp_path: Path,
    executor: RuntimeTaskExecutorPort | None = None,
) -> TeamCoordinator:
    runtime = LocalTaskRuntime(max_concurrency=4)
    return TeamCoordinator(
        LocalTeamStore(tmp_path / "teams.json"),
        runtime,
        TemplateTeamSubmissionFactory(
            _template(),
            lambda member: executor or ImmediateExecutor(),
        ),
    )


def _item(work_item_id: str = "change") -> TeamWorkItem:
    return TeamWorkItem(
        work_item_id=work_item_id,
        objective=f"complete {work_item_id}",
        role="coder",
        required_capabilities=("code",),
    )


def test_initial_run_and_team_lifecycle_are_separate(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = _coordinator(tmp_path)
        coordinator.create_team(_manifest(), (_item(),))

        handles = coordinator.dispatch_ready("team-1")
        await handles[0].wait()
        state = coordinator.sync("team-1")
        item = state.work_item("change")
        assert item is not None
        assert state.status is TeamStatus.READY_FOR_ACCEPTANCE
        assert item.current_run_id
        assert len(item.runs) == 1
        assert item.runs[0].reason is WorkItemRunReason.INITIAL
        assert item.runs[0].status is WorkItemRunStatus.COMPLETED
        assert item.runs[0].runtime_task_id == handles[0].task_id

        rejected = coordinator.reject_team_for_revision(
            "team-1",
            actor_id="lead",
            reason="acceptance requires a new implementation plan",
        )
        assert rejected.status is TeamStatus.REJECTED_FOR_REVISION
        revised = coordinator.apply_plan_control_revision(
            "team-1",
            PlanRevision(
                revision_id="plan-v2",
                parent_revision_id="plan-v1",
                trigger_fact="split implementation and validation",
            ),
            affected_work_item_ids=("change",),
            actor_member_id="lead",
        )
        assert revised.status is TeamStatus.ACTIVE
        item = revised.work_item("change")
        assert item is not None
        assert item.next_run_reason is WorkItemRunReason.PLAN_CHANGE

        rerun = coordinator.dispatch_ready("team-1")
        await rerun[0].wait()
        state = coordinator.sync("team-1")
        item = state.work_item("change")
        assert item is not None
        assert item.runs[-1].reason is WorkItemRunReason.PLAN_CHANGE
        assert item.runs[-1].reason_detail == (
            "split implementation and validation")
        assert state.status is TeamStatus.READY_FOR_ACCEPTANCE

        accepted = coordinator.accept_team(
            "team-1", actor_id="lead", evidence_refs=("tests",))
        assert accepted.status is TeamStatus.ACCEPTED
        assert accepted.accepted_by == "lead"

        archived = coordinator.archive_team(
            "team-1", actor_id="lead")
        assert archived.status is TeamStatus.ARCHIVED

    asyncio.run(scenario())


def test_reassignment_preserves_previous_run_and_reason(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = _coordinator(tmp_path, ReassignmentExecutor())
        coordinator.create_team(_manifest(), (_item(),))
        first = coordinator.dispatch_ready("team-1")
        await asyncio.sleep(0.02)

        await coordinator.reassign(
            "team-1",
            "change",
            member_id="backup",
            reason="executor unavailable",
        )
        item = coordinator.state("team-1").work_item("change")
        assert item is not None
        assert len(item.runs) == 1
        assert item.runs[0].status is WorkItemRunStatus.SUPERSEDED
        assert item.runs[0].outcome == "reassigned: executor unavailable"
        assert item.next_run_reason is WorkItemRunReason.REASSIGNMENT

        await coordinator.runtime.cancel(first[0].task_id)
        second = coordinator.dispatch_ready("team-1")
        assert len(second) == 1
        await second[0].wait()
        item = coordinator.sync("team-1").work_item("change")
        assert item is not None
        assert len(item.runs) == 2
        assert item.runs[1].reason is WorkItemRunReason.REASSIGNMENT
        assert item.runs[1].reason_detail == "executor unavailable"
        assert item.runs[1].executor_member_id == "backup"
        assert item.runs[1].status is WorkItemRunStatus.COMPLETED

    asyncio.run(scenario())


def test_artifact_bindings_version_patch_report_and_requirement_change(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = _coordinator(tmp_path)
        coordinator.create_team(
            _manifest(),
            (_item("change"), _item("verify")),
        )
        handles = coordinator.dispatch_ready("team-1")
        await asyncio.gather(*[handle.wait() for handle in handles])
        coordinator.sync("team-1")
        publisher = FakePublisher()

        patch_v1 = coordinator.publish_artifact(
            "team-1",
            "change",
            "lead",
            path=tmp_path / "change-v1.patch",
            publisher=publisher,
            artifact_role="patch",
            version_group_id="change-v1",
        )
        coordinator.publish_artifact(
            "team-1",
            "change",
            "lead",
            path=tmp_path / "tests-v1.json",
            publisher=publisher,
            artifact_role="test_report",
            version_group_id="change-v1",
        )
        patch_v2 = coordinator.publish_artifact(
            "team-1",
            "change",
            "lead",
            path=tmp_path / "change-v2.patch",
            publisher=publisher,
            artifact_role="patch",
            version_group_id="change-v2",
        )
        item = coordinator.state("team-1").work_item("change")
        assert item is not None
        patch_bindings = tuple(
            binding for binding in item.output_bindings
            if binding.role == "patch"
        )
        assert len(patch_bindings) == 2
        assert not patch_bindings[0].current
        assert patch_bindings[1].current
        assert patch_bindings[1].artifact_id == patch_v2.artifact_id
        assert (
            patch_bindings[1].supersedes_artifact_id
            == patch_v1.artifact_id
        )
        assert any(
            binding.role == "test_report" and binding.current
            for binding in item.output_bindings
        )

        coordinator.bind_input_artifact(
            "team-1",
            "verify",
            WorkItemInputArtifactBinding(
                binding_id="",
                name="patch",
                artifact_id=patch_v2.artifact_id,
                digest=patch_v2.digest,
                version_group_id="change-v2",
            ),
        )
        verify = coordinator.state("team-1").work_item("verify")
        assert verify is not None
        assert verify.input_bindings[0].artifact_id == patch_v2.artifact_id

        revised = coordinator.apply_requirement_revision(
            "team-1",
            revision_id="requirement-v2",
            digest="requirement-digest-v2",
            summary="tighten the accepted behaviour",
            affected_work_item_ids=("change",),
            actor_member_id="lead",
        )
        change = revised.work_item("change")
        assert change is not None
        assert change.status.value == "ready"
        assert change.requirement_revision_id == "requirement-v2"
        assert not any(binding.current for binding in change.output_bindings)
        assert revised.work_item("verify").status.value == "completed"
        assert revised.revisions[0].preserved_work_item_ids == ("verify",)

        rerun = coordinator.dispatch_ready("team-1")
        assert len(rerun) == 1
        await rerun[0].wait()
        change = coordinator.sync("team-1").work_item("change")
        assert change is not None
        assert change.runs[-1].reason is WorkItemRunReason.REQUIREMENT_CHANGE
        assert change.runs[-1].reason_detail == (
            "tighten the accepted behaviour")
        assert change.runs[-1].requirement_digest == "requirement-digest-v2"
        assert change.runs[0].status is WorkItemRunStatus.COMPLETED

    asyncio.run(scenario())


def test_blocker_resolution_persists_recovery_run(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        coordinator = _coordinator(tmp_path, OnceSlowExecutor())
        coordinator.create_team(_manifest(), (_item(),))
        first = coordinator.dispatch_ready("team-1")
        blocker = WorkItemBlocker(
            blocker_id="approval-wait",
            work_item_id="change",
            kind="approval",
            reason="security approval is required",
            required_condition="approved security review",
            wait_kind="condition",
            resume_token="security-review-42",
        )
        state = coordinator.add_blocker("team-1", blocker)
        item = state.work_item("change")
        assert item is not None
        assert item.status.value == "waiting"
        assert item.open_blockers[0].required_condition == (
            "approved security review")
        assert item.runs[0].status is WorkItemRunStatus.WAITING

        state = coordinator.resolve_blocker(
            "team-1",
            blocker.blocker_id,
            evidence_refs=("approval:security-review-42",),
        )
        item = state.work_item("change")
        assert item is not None
        assert item.status.value == "ready"
        assert item.next_run_reason is WorkItemRunReason.RECOVERY
        assert item.runs[0].status is WorkItemRunStatus.SUPERSEDED
        assert item.blockers[0].evidence_refs == (
            "approval:security-review-42",)

        await coordinator.runtime.cancel(first[0].task_id)
        second = coordinator.dispatch_ready("team-1")
        assert len(second) == 1
        await second[0].wait()
        item = coordinator.sync("team-1").work_item("change")
        assert item is not None
        assert item.runs[-1].reason is WorkItemRunReason.RECOVERY
        assert item.runs[-1].reason_detail == (
            "blocker resolved: approval-wait")

    asyncio.run(scenario())


def test_team_stop_policy_limits_runs_rework_cost_and_no_progress(
    tmp_path: Path,
) -> None:
    async def run_limit_scenario() -> None:
        coordinator = _coordinator(
            tmp_path / "runs",
        )
        coordinator.create_team(_manifest(
            stop_policy=TeamStopPolicy(
                max_total_runs=1,
                max_rework_rounds=1,
                on_stop="needs_user",
            ),
        ), (_item(),))
        handles = coordinator.dispatch_ready("team-1")
        await handles[0].wait()
        coordinator.sync("team-1")
        coordinator.request_rework(
            "team-1", "change", reason="test failed")
        assert coordinator.dispatch_ready("team-1") == ()
        state = coordinator.state("team-1")
        assert state.status is TeamStatus.NEEDS_USER
        assert "max_total_runs" in state.stop_decision.reasons

    async def cost_scenario() -> None:
        coordinator = _coordinator(
            tmp_path / "cost",
        )
        coordinator.create_team(
            _manifest(stop_policy=TeamStopPolicy(max_cost=1.0)),
            (_item(),),
        )
        handles = coordinator.dispatch_ready("team-1")
        await handles[0].wait()
        item = coordinator.state("team-1").work_item("change")
        assert item is not None
        state = coordinator.record_run_cost(
            "team-1",
            item.runs[0].run_id,
            cost_usd=1.0,
        )
        assert state.known_cost_usd == 1.0
        assert "max_cost" in coordinator.stop_decision(
            "team-1", additional_runs=0).reasons

    async def rework_scenario() -> None:
        coordinator = _coordinator(tmp_path / "rework")
        coordinator.create_team(
            _manifest(stop_policy=TeamStopPolicy(
                max_rework_rounds=1)),
            (_item(),),
        )
        handles = coordinator.dispatch_ready("team-1")
        await handles[0].wait()
        coordinator.sync("team-1")
        coordinator.request_rework(
            "team-1", "change", reason="first review")
        rerun = coordinator.dispatch_ready("team-1")
        await rerun[0].wait()
        item = coordinator.sync("team-1").work_item("change")
        assert item is not None
        assert item.runs[-1].reason is WorkItemRunReason.REWORK

        coordinator.request_rework(
            "team-1", "change", reason="second review")
        assert coordinator.dispatch_ready("team-1") == ()
        state = coordinator.state("team-1")
        assert state.status is TeamStatus.NEEDS_USER
        assert "max_rework_rounds" in state.stop_decision.reasons

    async def no_progress_scenario() -> None:
        coordinator = _coordinator(
            tmp_path / "progress",
            SlowExecutor(),
        )
        coordinator.create_team(
            _manifest(stop_policy=TeamStopPolicy(
                max_no_progress_rounds=2)),
            (_item(),),
        )
        handles = coordinator.dispatch_ready("team-1")
        await asyncio.sleep(0.02)
        coordinator.sync("team-1")
        state = coordinator.sync("team-1")
        assert state.status is TeamStatus.NEEDS_USER
        assert "max_no_progress_rounds" in state.stop_decision.reasons
        await coordinator.runtime.cancel(handles[0].task_id)

    async def scenario() -> None:
        await run_limit_scenario()
        await cost_scenario()
        await rework_scenario()
        await no_progress_scenario()

    asyncio.run(scenario())
