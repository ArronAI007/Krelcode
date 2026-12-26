"""Plan DAG join semantics, checkpoint reuse and Runtime node execution."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Mapping, Sequence, cast

from krelcode.contracts.application import (
    ApplicationRequestFactory,
    TaskBudget,
)
from krelcode.contracts.plan import PlanApprovalStatus, PlanControlMode, PlanDependencyPolicy, PlanNode, PlanNodeStatus
from krelcode.contracts.plan_control import PlanControl, PlanScheduler
from krelcode.contracts.plan_ops import parse_plan_nodes
from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeTaskState,
    RuntimeTaskStatus,
)
from krelcode.contracts.runtime_task import (
    AcceptanceContractReference,
    RuntimeTask,
    TaskSubmission,
    acceptance_contract_digest,
)
from krelcode.contracts.task_lifecycle import TaskResultLocation
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskRuntimePort
from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.contracts.workflow_checkpoint import (
    WorkflowCheckpointReuseStatus,
    bind_plan_node_checkpoint,
    evaluate_workflow_checkpoint_reuse,
)
from krelcode.contracts.workflow_execution import (
    WorkflowBranchCancellationStatus,
    WorkflowNodeExecution,
    WorkflowNodeExecutionStatus,
    WorkflowNodeSubmissionFactoryPort,
)
from krelcode.decision.governance.authority_lifecycle import InMemoryWorkflowCheckpointBindingStore
from krelcode.scheduling.runtime.execution import InMemoryWorkflowNodeExecutionStore, LocalWorkflowNodeExecutionStore, LocalTaskRuntime, LocalWorkflowRunner, TemplateWorkflowSubmissionFactory, WaitStoreWorkflowWaitResolver
from krelcode.state.session.state import SessionViewState
from krelcode.state.storage import LocalWorkflowCheckpointBindingStore
from krelcode.interfaces.ui.repl_surface import format_plan_lines
from krelcode.observability.metric_export import InMemoryMetricExporter


class _RecordingExecutor(RuntimeTaskExecutorPort):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, task: RuntimeTask) -> str:
        self.calls.append(task.task_id)
        return f"result:{task.message}"


class _SubmissionFactory:
    def build_submission(
        self,
        *,
        run_id: str,
        plan: PlanControl,
        node: PlanNode,
        inputs: Mapping[str, object],
        prior_executions: Sequence[object],
        existing_task_id: str = "",
    ) -> TaskSubmission | None:
        del run_id, plan, inputs, prior_executions, existing_task_id
        application = ApplicationRequestFactory.from_input_source(
            "headless",
            goal=node.objective,
            metadata={"workflow_node_id": node.id},
        )
        task = RuntimeTask(
            turn_id=f"turn:{node.id}",
            message=node.objective,
            application=application,
        )
        return TaskSubmission(
            name=node.objective,
            task=task,
            acceptance_ref=AcceptanceContractReference(
                contract_id=f"acceptance:{node.id}",
                digest=acceptance_contract_digest(
                    application.acceptance),
            ),
            resume_on_restart=True,
        )


def _factory() -> WorkflowNodeSubmissionFactoryPort:
    return cast(WorkflowNodeSubmissionFactoryPort, _SubmissionFactory())


def test_join_policies_cover_skipped_threshold_and_or_winner() -> None:
    dependency = PlanNode(
        id="inspect",
        objective="Inspect",
        status=PlanNodeStatus.COMPLETED,
    )
    success = PlanNode(
        id="fast",
        objective="Fast branch",
        status=PlanNodeStatus.COMPLETED,
        depends_on=("inspect",),
        completed_at=20.0,
    )
    skipped = PlanNode(
        id="skipped",
        objective="Skipped branch",
        status=PlanNodeStatus.SKIPPED,
        depends_on=("inspect",),
    )
    waiting = PlanNode(
        id="slow",
        objective="Slow branch",
        status=PlanNodeStatus.IN_PROGRESS,
        depends_on=("inspect",),
    )
    join = PlanNode(
        id="join",
        objective="Join branches",
        depends_on=("fast", "skipped", "slow"),
        dependency_policy=PlanDependencyPolicy.ANY_SUCCESS,
    )
    control = PlanControl.from_nodes(
        (dependency, success, skipped, waiting, join),
        mode=PlanControlMode.TODO,
        trigger_fact="join policy test",
    )

    decision = PlanScheduler().dependency_decision(control, join)
    assert decision.ready is True
    assert decision.selected_dependency_ids == ("fast",)
    assert decision.cancellation_node_ids == ("slow",)
    assert [node.id for node in PlanScheduler().ready_nodes(control)] == [
        "join"]

    terminal_join = PlanNode(
        id="terminal-join",
        objective="Continue after all terminal",
        depends_on=("fast", "skipped"),
        dependency_policy=PlanDependencyPolicy.ALL_TERMINAL,
        min_successful_dependencies=1,
    )
    terminal_control = PlanControl.from_nodes(
        (dependency, success, skipped, terminal_join),
        mode=PlanControlMode.TODO,
        trigger_fact="all terminal test",
    )
    terminal = PlanScheduler().dependency_decision(
        terminal_control, terminal_join)
    assert terminal.ready is True
    assert terminal.selected_dependency_ids == ("fast",)

    strict_join = PlanNode(
        id="strict-join",
        objective="Require success",
        depends_on=("fast", "skipped"),
    )
    strict_control = PlanControl.from_nodes(
        (dependency, success, skipped, strict_join),
        mode=PlanControlMode.TODO,
        trigger_fact="all success test",
    )
    strict = PlanScheduler().dependency_decision(
        strict_control, strict_join)
    assert strict.ready is False

    failed = PlanNode(
        id="failed",
        objective="Failed branch",
        status=PlanNodeStatus.FAILED,
        depends_on=("inspect",),
    )
    any_join = PlanNode(
        id="any-join",
        objective="Any failed join",
        depends_on=("skipped", "failed"),
        dependency_policy=PlanDependencyPolicy.ANY_SUCCESS,
    )
    failed_control = PlanControl.from_nodes(
        (dependency, skipped, failed, any_join),
        mode=PlanControlMode.TODO,
        trigger_fact="no successful branch",
    )
    no_winner = PlanScheduler().dependency_decision(
        failed_control, any_join)
    assert no_winner.ready is False
    assert no_winner.selected_dependency_ids == ()


def test_plan_parser_preserves_explicit_join_policy() -> None:
    nodes = parse_plan_nodes([
        {"id": "a", "objective": "A", "status": "completed"},
        {"id": "b", "objective": "B", "status": "failed"},
        {
            "id": "join",
            "objective": "Join",
            "depends_on": ["a", "b"],
            "dependency_policy": "all_terminal",
            "min_successful_dependencies": 1,
        },
    ])
    assert nodes[2].dependency_policy is (
        PlanDependencyPolicy.ALL_TERMINAL)
    assert nodes[2].min_successful_dependencies == 1


def test_checkpoint_reuse_is_revision_input_and_side_effect_aware() -> None:
    checkpoint = RuntimeCheckpointRef(
        checkpoint_id="checkpoint-node",
        kind="workflow_node",
        task_id="runtime-node",
        digest="state-digest",
        safe_to_resume=True,
    )
    node = PlanNode(id="node", objective="Run node")
    binding = bind_plan_node_checkpoint(
        task_id="parent-task",
        runtime_task_id="runtime-node",
        plan_id="plan-1",
        plan_revision_id="revision-1",
        node=node,
        checkpoint=checkpoint,
        inputs={"prompt": "same"},
        outputs={"result": "value"},
    )
    assert binding.runtime_task_id == "runtime-node"
    reusable = evaluate_workflow_checkpoint_reuse(
        node_id=node.id,
        binding=binding,
        checkpoint=checkpoint,
        plan_id="plan-1",
        plan_revision_id="revision-1",
        inputs={"prompt": "same"},
    )
    assert reusable.status is WorkflowCheckpointReuseStatus.REUSE

    changed = evaluate_workflow_checkpoint_reuse(
        node_id=node.id,
        binding=binding,
        checkpoint=checkpoint,
        plan_id="plan-1",
        plan_revision_id="revision-1",
        inputs={"prompt": "changed"},
    )
    assert changed.status is WorkflowCheckpointReuseStatus.REEXECUTE

    stale_revision = evaluate_workflow_checkpoint_reuse(
        node_id=node.id,
        binding=binding,
        checkpoint=checkpoint,
        plan_id="plan-1",
        plan_revision_id="revision-2",
        inputs={"prompt": "same"},
    )
    assert stale_revision.status is WorkflowCheckpointReuseStatus.REEXECUTE

    unsafe = evaluate_workflow_checkpoint_reuse(
        node_id=node.id,
        binding=binding,
        checkpoint=RuntimeCheckpointRef(
            checkpoint_id="checkpoint-node",
            kind="workflow_node",
            task_id="runtime-node",
            digest="state-digest",
            safe_to_resume=False,
        ),
        plan_id="plan-1",
        plan_revision_id="revision-1",
        inputs={"prompt": "same"},
    )
    assert unsafe.status is WorkflowCheckpointReuseStatus.REEXECUTE

    missing_output = evaluate_workflow_checkpoint_reuse(
        node_id=node.id,
        binding=replace(binding, output_digest=""),
        checkpoint=checkpoint,
        plan_id="plan-1",
        plan_revision_id="revision-1",
        inputs={"prompt": "same"},
    )
    assert missing_output.status is (
        WorkflowCheckpointReuseStatus.REEXECUTE)
    assert "output" in missing_output.reason

    unknown_effect = TaskSideEffectRecord(
        effect_id="effect-unknown",
        task_id="runtime-node",
        kind="write",
        resource="repo",
        status=SideEffectStatus.UNKNOWN,
    )
    queried = evaluate_workflow_checkpoint_reuse(
        node_id=node.id,
        binding=binding,
        checkpoint=checkpoint,
        plan_id="plan-1",
        plan_revision_id="revision-1",
        inputs={"prompt": "same"},
        side_effects=(unknown_effect,),
    )
    assert queried.status is WorkflowCheckpointReuseStatus.QUERY_SIDE_EFFECT
    assert queried.side_effect_ids == ("effect-unknown",)


def test_workflow_runner_uses_runtime_tasks_and_reuses_checkpoint(
    tmp_path,
) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(max_concurrency=2)
        executor = _RecordingExecutor()
        exporter = InMemoryMetricExporter()
        binding_path = tmp_path / "workflow-bindings.json"
        bindings = LocalWorkflowCheckpointBindingStore(binding_path)
        executions = InMemoryWorkflowNodeExecutionStore()
        plan = PlanControl.from_nodes(
            (
                PlanNode(id="inspect", objective="Inspect repository"),
                PlanNode(
                    id="implement",
                    objective="Implement change",
                    depends_on=("inspect",),
                ),
            ),
            mode=PlanControlMode.TODO,
            trigger_fact="workflow runner test",
        )
        runner = LocalWorkflowRunner(
            runtime,
            run_id="task-parent",
            binding_store=bindings,
            execution_store=executions,
            submission_factory=_factory(),
            executors={"inspect": executor, "implement": executor},
            metric_exporter=exporter,
        )
        first = await runner.run_once(plan)
        inspect_execution = next(
            item for item in first.executions
            if item.node_id == "inspect")
        assert inspect_execution.runtime_task_id.startswith(
            "workflow-node-")
        await runtime.wait(inspect_execution.runtime_task_id)
        second = await runner.run_once(plan)
        inspect = next(
            item for item in second.plan.nodes if item.id == "inspect")
        assert inspect.status is PlanNodeStatus.COMPLETED
        binding = bindings.for_node(
            "task-parent", "inspect", plan.revision.revision_id)
        assert binding is not None
        assert binding.runtime_task_id == inspect_execution.runtime_task_id
        restored_bindings = LocalWorkflowCheckpointBindingStore(
            binding_path)
        assert restored_bindings.for_node(
            "task-parent", "inspect", plan.revision.revision_id
        ) == binding
        assert exporter.counter_value(
            "krelcode.workflow.checkpoint_decisions",
            {"policy": "checkpoint", "outcome": "reexecute"},
        ) >= 1
        assert exporter.counter_value(
            "krelcode.workflow.join_decisions",
            {"policy": "all_success", "outcome": "ready"},
        ) >= 1

        reuse_exporter = InMemoryMetricExporter()
        replay_runner = LocalWorkflowRunner(
            runtime,
            run_id="task-parent",
            binding_store=restored_bindings,
            execution_store=InMemoryWorkflowNodeExecutionStore(),
            submission_factory=_factory(),
            executors={"inspect": executor, "implement": executor},
            metric_exporter=reuse_exporter,
        )
        calls_before_reuse = len(executor.calls)
        reused = await replay_runner.run_once(plan)
        inspect_reused = next(
            item for item in reused.executions
            if item.node_id == "inspect")
        assert inspect_reused.status is WorkflowNodeExecutionStatus.REUSED
        assert len(executor.calls) == calls_before_reuse
        assert next(
            item for item in reused.plan.nodes if item.id == "inspect"
        ).status is PlanNodeStatus.COMPLETED
        assert reuse_exporter.counter_value(
            "krelcode.workflow.checkpoint_decisions",
            {"policy": "checkpoint", "outcome": "reuse"},
        ) == 1

    asyncio.run(scenario())


def test_template_workflow_factory_preserves_parent_runtime_contract() -> None:
    application = ApplicationRequestFactory.from_input_source(
        "headless",
        goal="Parent workflow",
        budget=TaskBudget(max_steps=12),
    )
    task = RuntimeTask(
        turn_id="parent-turn",
        message="Parent workflow",
        application=application,
    )
    template = TaskSubmission(
        name="Parent workflow",
        task=task,
        acceptance_ref=AcceptanceContractReference(
            contract_id="acceptance:parent",
            digest=acceptance_contract_digest(application.acceptance),
        ),
        session_id="session-1",
        resume_on_restart=True,
    )
    factory = TemplateWorkflowSubmissionFactory(template)
    plan = PlanControl.from_nodes(
        (
            PlanNode(
                id="verify",
                objective="Verify migration rollback",
                acceptance_checks=("rollback succeeds",),
            ),
        ),
        mode=PlanControlMode.TODO,
        trigger_fact="template factory",
    )
    submission = factory.build_submission(
        run_id="task-parent",
        plan=plan,
        node=plan.nodes[0],
        inputs={},
        prior_executions=(),
    )
    assert submission.name == "Verify migration rollback"
    assert submission.task.application.budget.max_steps == 12
    assert submission.task.application.acceptance.criteria == (
        "rollback succeeds",)
    assert submission.task.identity == template.task.identity
    assert submission.task.sandbox == template.task.sandbox
    assert submission.session_id == "session-1"


def test_local_workflow_execution_store_round_trips(tmp_path) -> None:
    path = tmp_path / "workflow-executions.json"
    store = LocalWorkflowNodeExecutionStore(path)
    execution = WorkflowNodeExecution(
        run_id="task-parent",
        plan_id="plan-1",
        plan_revision_id="revision-1",
        node_id="inspect",
        status=WorkflowNodeExecutionStatus.WAITING,
        runtime_task_id="runtime-node",
        wait_id="wait-1",
        approval_case_id="case-1",
        submitted_at=1.0,
        updated_at=2.0,
    )
    store.put(execution)
    restored = LocalWorkflowNodeExecutionStore(path).for_node(
        "task-parent", "revision-1", "inspect")
    assert restored == execution


class _FakeRuntime:
    def __init__(self) -> None:
        self.states: dict[str, RuntimeTaskState] = {}
        self.cancel_succeeds = False
        self.events: list[tuple[str, str, Mapping[str, object]]] = []

    def submit_submission(
        self,
        submission: TaskSubmission,
        executor: RuntimeTaskExecutorPort,
    ) -> object:
        del executor
        task = submission.to_runtime_task()
        self.states[task.task_id] = RuntimeTaskState(
            task_id=task.task_id,
            turn_id=task.turn_id,
            status=RuntimeTaskStatus.RUNNING,
            parent_task_id=task.parent_task_id,
            root_task_id=task.root_task_id,
            updated_at=time.time(),
        )
        return SimpleNamespace(task_id=task.task_id, turn_id=task.turn_id)

    def inspect(self, task_id: str) -> RuntimeTaskState:
        return self.states[task_id]

    async def cancel(self, task_id: str) -> bool:
        state = self.states[task_id]
        if self.cancel_succeeds:
            self.states[task_id] = RuntimeTaskState(
                task_id=state.task_id,
                turn_id=state.turn_id,
                status=RuntimeTaskStatus.CANCELLED,
                parent_task_id=state.parent_task_id,
                root_task_id=state.root_task_id,
                updated_at=time.time(),
            )
            return True
        return False

    def state_ref(self, task_id: str):
        state = self.states[task_id]
        return SimpleNamespace(state_id=f"{task_id}:{state.sequence}")

    def request_checkpoint(
        self,
        task_id: str,
        trigger: object,
        *,
        reason: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> RuntimeCheckpointRef:
        del trigger, reason, metadata
        return RuntimeCheckpointRef(
            checkpoint_id=f"checkpoint-{task_id}",
            kind="workflow_node",
            task_id=task_id,
            digest="runtime-digest",
            safe_to_resume=True,
        )

    def record_checkpoint(
        self,
        task_id: str,
        checkpoint: RuntimeCheckpointRef,
    ) -> RuntimeTaskState:
        state = self.states[task_id]
        self.states[task_id] = RuntimeTaskState(
            task_id=state.task_id,
            turn_id=state.turn_id,
            status=state.status,
            checkpoint=checkpoint,
            parent_task_id=state.parent_task_id,
            root_task_id=state.root_task_id,
            updated_at=state.updated_at,
        )
        return self.states[task_id]

    def record_event(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
        event_id: str = "",
    ) -> object:
        del event_id
        self.events.append((task_id, event_type, payload))
        return SimpleNamespace(sequence=len(self.events))


def test_any_success_cancel_failure_is_reported_and_late_result_audited(
) -> None:
    async def scenario() -> None:
        runtime = _FakeRuntime()
        exporter = InMemoryMetricExporter()
        runner = LocalWorkflowRunner(
            cast(RuntimeTaskRuntimePort, runtime),
            run_id="task-parent",
            binding_store=InMemoryWorkflowCheckpointBindingStore(),
            execution_store=InMemoryWorkflowNodeExecutionStore(),
            submission_factory=_factory(),
            executors={
                "fast": _RecordingExecutor(),
                "slow": _RecordingExecutor(),
                "join": _RecordingExecutor(),
            },
            metric_exporter=exporter,
        )
        plan = PlanControl.from_nodes(
            (
                PlanNode(
                    id="root",
                    objective="Root",
                    status=PlanNodeStatus.COMPLETED,
                    owner="planner",
                    evidence_refs=("fixture:root",),
                ),
                PlanNode(
                    id="fast",
                    objective="Fast",
                    depends_on=("root",),
                    parallel_group="race",
                    owner="executor",
                ),
                PlanNode(
                    id="slow",
                    objective="Slow",
                    depends_on=("root",),
                    parallel_group="race",
                    owner="executor",
                ),
                PlanNode(
                    id="join",
                    objective="Join",
                    depends_on=("fast", "slow"),
                    dependency_policy=PlanDependencyPolicy.ANY_SUCCESS,
                    owner="verifier",
                ),
            ),
            mode=PlanControlMode.PLANNER_EXECUTOR,
            trigger_fact="any success race",
        )
        started = await runner.run_once(plan)
        fast = next(
            item for item in started.executions if item.node_id == "fast")
        fast_state = runtime.states[fast.runtime_task_id]
        runtime.states[fast.runtime_task_id] = RuntimeTaskState(
            task_id=fast_state.task_id,
            turn_id=fast_state.turn_id,
            status=RuntimeTaskStatus.COMPLETED,
            parent_task_id=fast_state.parent_task_id,
            root_task_id=fast_state.root_task_id,
            result=TaskResultLocation(
                kind="inline",
                uri=f"task:{fast_state.task_id}:result",
                artifact_ids=(),
                digest="fast-result",
                summary="fast",
            ),
            updated_at=time.time(),
        )
        selected = await runner.run_once(started.plan)
        cancellation = next(
            item for item in selected.cancellations
            if item.branch_node_id == "slow")
        assert cancellation.status is WorkflowBranchCancellationStatus.FAILED
        assert selected.requires_reconciliation is True
        assert exporter.counter_value(
            "krelcode.workflow.branch_cancellations",
            {"policy": "any_success", "outcome": "failed"},
        ) == 1
        join = next(
            item for item in selected.plan.nodes if item.id == "join")
        assert join.metadata["join_winner_ids"] == ["fast"]
        assert join.metadata["join_winner_binding_ids"]
        assert join.metadata["join_winner_checkpoint_ids"] == [
            f"checkpoint-{fast.runtime_task_id}"]

        slow = next(
            item for item in selected.executions if item.node_id == "slow")
        slow_state = runtime.states[slow.runtime_task_id]
        runtime.states[slow.runtime_task_id] = RuntimeTaskState(
            task_id=slow_state.task_id,
            turn_id=slow_state.turn_id,
            status=RuntimeTaskStatus.COMPLETED,
            parent_task_id=slow_state.parent_task_id,
            root_task_id=slow_state.root_task_id,
            updated_at=time.time() + 1,
        )
        late_cycle = await runner.run_once(selected.plan)
        assert any(
            item.branch_node_id == "slow"
            for item in late_cycle.late_results
        )
        assert exporter.counter_value(
            "krelcode.workflow.late_results",
            {"policy": "any_success", "outcome": "completed"},
        ) == 1
        assert any(
            event_type == "workflow_branch_late_result"
            for _, event_type, _ in runtime.events
        )
        late_join = next(
            item for item in late_cycle.plan.nodes if item.id == "join")
        assert late_join.metadata["join_winner_ids"] == ["fast"]
        late_slow = next(
            item for item in late_cycle.plan.nodes if item.id == "slow")
        assert late_slow.status is PlanNodeStatus.CANCELLED

    asyncio.run(scenario())


def test_workflow_wait_maps_existing_wait_and_approval_ids() -> None:
    async def scenario() -> None:
        runtime = _FakeRuntime()
        exporter = InMemoryMetricExporter()
        runner = LocalWorkflowRunner(
            cast(RuntimeTaskRuntimePort, runtime),
            run_id="task-parent",
            binding_store=InMemoryWorkflowCheckpointBindingStore(),
            execution_store=InMemoryWorkflowNodeExecutionStore(),
            submission_factory=_factory(),
            executors={"approve": _RecordingExecutor()},
            wait_resolver=WaitStoreWorkflowWaitResolver(SimpleNamespace(
                find_pending=lambda **_kwargs: (
                    SimpleNamespace(
                        wait_id="wait-1",
                        approval_case_id="case-1",
                    ),
                ),
            )),
            metric_exporter=exporter,
        )
        plan = PlanControl.from_nodes(
            (PlanNode(id="approve", objective="Approve"),),
            mode=PlanControlMode.TODO,
            trigger_fact="wait mapping",
        )
        started = await runner.run_once(plan)
        execution = started.executions[0]
        state = runtime.states[execution.runtime_task_id]
        runtime.states[execution.runtime_task_id] = RuntimeTaskState(
            task_id=state.task_id,
            turn_id=state.turn_id,
            status=RuntimeTaskStatus.WAITING,
            parent_task_id=state.parent_task_id,
            root_task_id=state.root_task_id,
            wait_reason="approval",
            wait_kind="approval",
            resume_token="wait-1",
            waiting_since=time.time(),
            updated_at=time.time(),
        )
        waited = await runner.run_once(started.plan)
        node = waited.plan.nodes[0]
        assert node.status is PlanNodeStatus.WAITING
        assert node.wait_id == "wait-1"
        assert node.approval_case_id == "case-1"
        assert exporter.counter_value(
            "krelcode.workflow.waiting_transitions",
            {"role": "executor", "status": "waiting"},
        ) == 1

    asyncio.run(scenario())


def test_workflow_runner_does_not_execute_pending_plan_approval() -> None:
    async def scenario() -> None:
        runtime = _FakeRuntime()
        runner = LocalWorkflowRunner(
            cast(RuntimeTaskRuntimePort, runtime),
            run_id="task-parent",
            binding_store=InMemoryWorkflowCheckpointBindingStore(),
            execution_store=InMemoryWorkflowNodeExecutionStore(),
            submission_factory=_factory(),
            executors={"apply": _RecordingExecutor()},
        )
        plan = PlanControl.from_nodes(
            (PlanNode(id="apply", objective="Apply risky change"),),
            mode=PlanControlMode.PLAN_MODE,
            approval=PlanApprovalStatus.PENDING,
            trigger_fact="requires approval",
        )
        cycle = await runner.run_once(plan)
        assert cycle.executions == ()
        assert cycle.reason == "workflow approval is not executable"
        assert runtime.states == {}

    asyncio.run(scenario())


def test_plan_view_exposes_wait_retry_checkpoint_and_cancel_reason() -> None:
    node = PlanNode(
        id="approval",
        objective="Approve deployment",
        status=PlanNodeStatus.WAITING,
        dependency_policy=PlanDependencyPolicy.ALL_TERMINAL,
        wait_id="wait-1",
        approval_case_id="case-1",
        checkpoint_id="checkpoint-1234567890",
        retry_count=2,
        cancel_reason="awaiting approver",
    )
    control = PlanControl.from_nodes(
        (node,),
        mode=PlanControlMode.TODO,
        trigger_fact="waiting for approval",
    )
    state = SessionViewState()
    state.plan_items = ("Approve deployment",)
    state.plan_statuses = ("waiting",)
    state.plan_control = control.as_dict()

    rendered = "\n".join(format_plan_lines(state))
    assert "[~]" in rendered
    assert "join=all_terminal" in rendered
    assert "retry=2" in rendered
    assert "wait=wait-1" in rendered
    assert "approval=case-1" in rendered
    assert "checkpoint=checkpoint-1234567" in rendered
    assert "reason=awaiting approver" in rendered


def test_agent_runtime_explicit_plan_workflow_dispatch(tmp_path) -> None:
    from dataclasses import replace as dc_replace

    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
    from krelcode.scheduling.bootstrap.application_stages.core_execution import wire_plan_workflow_driver
    from krelcode.decision.llm.providers.mock import MockProvider
    from krelcode.execution.safety.policy import AllowAllPolicy
    from krelcode.execution.safety.tool_context import ToolContext
    from krelcode.execution.tools.registry import ToolRegistry

    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=["executor done", "verify done"]),
            registry=ToolRegistry(),
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        task_runtime = LocalTaskRuntime(state_path=tmp_path / "tasks.json")
        runtime = AgentRuntime(loop, task_runtime=task_runtime)
        request = ApplicationRequestFactory.from_input_source(
            "headless", goal="plan workflow")
        loop.application_request = request
        control = PlanControl.from_nodes(
            (
                PlanNode(
                    id="plan", objective="Plan", status=PlanNodeStatus.COMPLETED,
                    owner="planner", evidence_refs=("read:1",)),
                PlanNode(
                    id="execute", objective="Execute", status=PlanNodeStatus.PENDING,
                    owner="executor", depends_on=("plan",)),
                PlanNode(
                    id="verify", objective="Verify", status=PlanNodeStatus.PENDING,
                    owner="verifier", depends_on=("execute",)),
            ),
            mode=PlanControlMode.PLANNER_EXECUTOR,
            trigger_fact="planner_executor dispatch",
        )
        loop.tool_context = dc_replace(
            loop.tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )
        wire_plan_workflow_driver(runtime, task_runtime, tmp_path)

        first = await runtime.dispatch_plan_workflow()
        assert first is not None
        execute_node = next(n for n in first.nodes if n.id == "execute")
        assert execute_node.status is PlanNodeStatus.IN_PROGRESS
        assert execute_node.runtime_task_id
        state = task_runtime.inspect(execute_node.runtime_task_id)
        assert state.parent_task_id == ""
        assert state.root_task_id == execute_node.runtime_task_id
        from krelcode.scheduling.runtime.execution.runtime_snapshot import TaskRuntimeSnapshot
        snapshot_tasks = TaskRuntimeSnapshot(task_runtime).snapshot().tasks
        assert snapshot_tasks is not None
        assert snapshot_tasks.children_pending == 0
        await task_runtime.wait(execute_node.runtime_task_id)

        second = await runtime.dispatch_plan_workflow()
        assert second is not None
        done = {node.id: node for node in second.nodes}
        assert done["execute"].status is PlanNodeStatus.COMPLETED
        assert done["execute"].runtime_task_id == execute_node.runtime_task_id
        assert done["verify"].runtime_task_id != ""

        await task_runtime.wait(done["verify"].runtime_task_id)
        third = await runtime.dispatch_plan_workflow()
        assert third is not None
        assert {n.id: n.status for n in third.nodes}["verify"] is (
            PlanNodeStatus.COMPLETED)
        assert loop.tool_context.plan_control is not None
        assert loop.tool_context.plan_control.nodes[2].status is (
            PlanNodeStatus.COMPLETED)

    asyncio.run(scenario())


def test_auto_workflow_triggers_after_parent_turn_completes(tmp_path) -> None:
    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
    from krelcode.scheduling.bootstrap.application_stages.core_execution import wire_plan_workflow_driver
    from krelcode.core.messages import Message, ToolCall
    from krelcode.decision.llm.providers.mock import MockProvider
    from krelcode.execution.safety.policy import AllowAllPolicy
    from krelcode.execution.safety.tool_context import ToolContext
    from krelcode.execution.tools.extension.update_plan import UpdatePlanTool
    from krelcode.execution.tools.registry import ToolRegistry

    call = ToolCall("plan-1", "update_plan", {
        "items": [
            {
                "id": "plan", "step": "Plan", "status": "completed",
                "owner": "planner", "acceptance_checks": ["scope known"],
                "evidence_refs": ["repo-map:1"],
            },
            {
                "id": "execute", "step": "Execute", "status": "pending",
                "owner": "executor", "depends_on": ["plan"],
            },
            {
                "id": "verify", "step": "Verify", "status": "pending",
                "owner": "verifier", "depends_on": ["execute"],
            },
        ],
        "trigger_fact": "planner_executor plan ready",
    })

    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=[
                Message.assistant(tool_calls=[call]),
                "plan ready",
                "executor done",
                "verify done",
            ]),
            registry=ToolRegistry([UpdatePlanTool()]),
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
            default_task_shape="long-horizon",
        )
        task_runtime = LocalTaskRuntime(state_path=tmp_path / "tasks.json")
        runtime = AgentRuntime(loop, task_runtime=task_runtime)
        wire_plan_workflow_driver(runtime, task_runtime, tmp_path)

        await runtime.run_once("long migration")
        for _ in range(100):
            auto = runtime._auto_workflow_task
            if auto is not None and not auto.done():
                await auto
                break
            await asyncio.sleep(0.02)
        auto = runtime._auto_workflow_task
        if auto is not None and not auto.done():
            await auto
        control = loop.tool_context.plan_control
        assert control is not None
        statuses = {node.id: node.status for node in control.nodes}
        assert statuses["execute"] is PlanNodeStatus.COMPLETED
        assert statuses["verify"] is PlanNodeStatus.COMPLETED

    asyncio.run(scenario())


def test_auto_workflow_respects_plan_mode_approval(tmp_path) -> None:
    from dataclasses import replace as dc_replace

    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
    from krelcode.decision.llm.providers.mock import MockProvider
    from krelcode.execution.safety.policy import AllowAllPolicy
    from krelcode.execution.safety.tool_context import ToolContext
    from krelcode.execution.tools.registry import ToolRegistry

    class _Driver:
        def __init__(self) -> None:
            self.calls = 0

        async def dispatch(self, control, *, template=None):
            del template
            self.calls += 1
            return control

    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=[]),
            registry=ToolRegistry(),
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        runtime = AgentRuntime(loop)
        driver = _Driver()
        runtime.plan_workflow = driver
        loop.application_request = ApplicationRequestFactory.from_input_source(
            "repl", goal="plan mode approval")
        control = PlanControl.from_nodes(
            (
                PlanNode(id="a", objective="Run", status=PlanNodeStatus.PENDING),
                PlanNode(
                    id="b", objective="Verify", status=PlanNodeStatus.PENDING,
                    depends_on=("a",)),
            ),
            mode=PlanControlMode.PLAN_MODE,
            approval=PlanApprovalStatus.PENDING,
            trigger_fact="awaiting approval",
        )
        loop.tool_context = dc_replace(
            loop.tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )
        assert runtime.schedule_plan_workflow() is False
        assert runtime._auto_workflow_task is None
        assert driver.calls == 0

        approved = control.with_approval(PlanApprovalStatus.APPROVED)
        loop.tool_context = dc_replace(
            loop.tool_context, plan_control=approved)
        assert runtime.schedule_plan_workflow() is True
        auto = runtime._auto_workflow_task
        assert auto is not None
        await auto
        assert driver.calls == 1

    asyncio.run(scenario())


def test_auto_workflow_continues_after_node_wait_error(tmp_path) -> None:
    from dataclasses import replace as dc_replace

    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
    from krelcode.decision.llm.providers.mock import MockProvider
    from krelcode.execution.safety.policy import AllowAllPolicy
    from krelcode.execution.safety.tool_context import ToolContext
    from krelcode.execution.tools.registry import ToolRegistry

    completed = PlanControl.from_nodes(
        (
            PlanNode(
                id="plan", objective="Plan", status=PlanNodeStatus.COMPLETED,
                owner="planner", evidence_refs=("read:1",)),
            PlanNode(
                id="execute", objective="Execute", status=PlanNodeStatus.COMPLETED,
                owner="executor", depends_on=("plan",),
                evidence_refs=("runtime-task:task-x",)),
            PlanNode(
                id="verify", objective="Verify", status=PlanNodeStatus.COMPLETED,
                owner="verifier", depends_on=("execute",),
                evidence_refs=("runtime-task:task-y",)),
        ),
        mode=PlanControlMode.PLANNER_EXECUTOR,
        trigger_fact="completed",
    )
    in_progress = PlanControl.from_nodes(
        (
            PlanNode(
                id="plan", objective="Plan", status=PlanNodeStatus.COMPLETED,
                owner="planner", evidence_refs=("read:1",)),
            PlanNode(
                id="execute", objective="Execute", status=PlanNodeStatus.IN_PROGRESS,
                owner="executor", depends_on=("plan",),
                runtime_task_id="task-x"),
            PlanNode(
                id="verify", objective="Verify", status=PlanNodeStatus.PENDING,
                owner="verifier", depends_on=("execute",)),
        ),
        mode=PlanControlMode.PLANNER_EXECUTOR,
        trigger_fact="node running",
    )

    class _Driver:
        def __init__(self) -> None:
            self.calls = 0

        async def dispatch(self, control, *, template=None):
            del control, template
            self.calls += 1
            return in_progress if self.calls == 1 else completed

    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=[]),
            registry=ToolRegistry(),
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        runtime = AgentRuntime(loop)
        driver = _Driver()
        runtime.plan_workflow = driver
        loop.application_request = ApplicationRequestFactory.from_input_source(
            "repl", goal="auto workflow")
        loop.tool_context = dc_replace(
            loop.tool_context,
            plan_control=in_progress,
            plan_control_mode=in_progress.mode,
        )

        async def failing_wait(task_id: str) -> None:
            raise RuntimeError(f"node task failed: {task_id}")

        setattr(runtime, "_wait_plan_task", failing_wait)
        assert runtime.schedule_plan_workflow() is True
        auto = runtime._auto_workflow_task
        assert auto is not None
        await auto
        assert driver.calls == 2
        assert "node task failed" in runtime.last_workflow_error

    asyncio.run(scenario())


def test_parallel_group_nodes_run_concurrently_via_inline_subagents(
    tmp_path,
) -> None:
    from dataclasses import replace as dc_replace
    from types import SimpleNamespace

    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
    from krelcode.scheduling.bootstrap.application_stages.core_execution import wire_plan_workflow_driver
    from krelcode.decision.llm.providers.mock import MockProvider
    from krelcode.execution.safety.policy import AllowAllPolicy
    from krelcode.execution.safety.tool_context import ToolContext
    from krelcode.execution.tools.registry import ToolRegistry

    class _FakeSubagents:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0
            self.handles: dict[str, object] = {}

        async def spawn(self, task, *, definition="", inline=False):
            assert inline is True
            agent_id = f"a{len(self.handles) + 1}"
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            handle = SimpleNamespace(
                id=agent_id, error=None, result=f"done:{task}")
            self.handles[agent_id] = handle
            return handle

        async def wait(self, agent_id, timeout=None):
            del timeout
            await asyncio.sleep(0.3)
            self.active -= 1
            return self.handles[agent_id]

    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=["verify done"]),
            registry=ToolRegistry(),
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        task_runtime = LocalTaskRuntime(
            state_path=tmp_path / "tasks.json", max_concurrency=2)
        runtime = AgentRuntime(loop, task_runtime=task_runtime)
        fake = _FakeSubagents()
        loop.application_request = ApplicationRequestFactory.from_input_source(
            "repl", goal="parallel workflow")
        control = PlanControl.from_nodes(
            (
                PlanNode(
                    id="plan", objective="Plan", status=PlanNodeStatus.COMPLETED,
                    owner="planner", evidence_refs=("read:1",)),
                PlanNode(
                    id="a", objective="Do A", status=PlanNodeStatus.PENDING,
                    owner="executor", depends_on=("plan",),
                    parallel_group="race"),
                PlanNode(
                    id="b", objective="Do B", status=PlanNodeStatus.PENDING,
                    owner="executor", depends_on=("plan",),
                    parallel_group="race"),
                PlanNode(
                    id="verify", objective="Verify", status=PlanNodeStatus.PENDING,
                    owner="verifier", depends_on=("a", "b")),
            ),
            mode=PlanControlMode.PLANNER_EXECUTOR,
            trigger_fact="parallel group",
        )
        loop.tool_context = dc_replace(
            loop.tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )
        wire_plan_workflow_driver(
            runtime, task_runtime, tmp_path, subagents=fake)

        first = await runtime.dispatch_plan_workflow()
        assert first is not None
        nodes = {node.id: node for node in first.nodes}
        assert nodes["a"].status is PlanNodeStatus.IN_PROGRESS
        assert nodes["b"].status is PlanNodeStatus.IN_PROGRESS
        await asyncio.gather(
            task_runtime.wait(nodes["a"].runtime_task_id),
            task_runtime.wait(nodes["b"].runtime_task_id),
        )
        assert fake.max_active == 2, "parallel_group 节点应并发执行"

        second = await runtime.dispatch_plan_workflow()
        assert second is not None
        nodes = {node.id: node for node in second.nodes}
        assert nodes["a"].status is PlanNodeStatus.COMPLETED
        assert nodes["b"].status is PlanNodeStatus.COMPLETED
        assert nodes["verify"].runtime_task_id
        await task_runtime.wait(nodes["verify"].runtime_task_id)

    asyncio.run(scenario())


def test_plan_node_owner_maps_to_inline_subagent_definition(tmp_path) -> None:
    from dataclasses import replace as dc_replace
    from types import SimpleNamespace

    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
    from krelcode.scheduling.bootstrap.application_stages.core_execution import wire_plan_workflow_driver
    from krelcode.decision.llm.providers.mock import MockProvider
    from krelcode.execution.safety.policy import AllowAllPolicy
    from krelcode.execution.safety.tool_context import ToolContext
    from krelcode.execution.tools.registry import ToolRegistry

    class _FakeSubagents:
        def __init__(self) -> None:
            self.definitions: list[str] = []

        async def spawn(self, task, *, definition="", inline=False):
            assert inline is True
            self.definitions.append(definition)
            handle = SimpleNamespace(
                id=f"a{len(self.definitions)}", error=None,
                result=f"done:{definition}:{task}")
            self._handles = getattr(self, "_handles", {})
            self._handles[handle.id] = handle
            return handle

        async def wait(self, agent_id, timeout=None):
            del timeout
            return getattr(self, "_handles")[agent_id]

    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=[]),
            registry=ToolRegistry(),
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        task_runtime = LocalTaskRuntime(state_path=tmp_path / "tasks.json")
        runtime = AgentRuntime(loop, task_runtime=task_runtime)
        fake = _FakeSubagents()
        loop.application_request = ApplicationRequestFactory.from_input_source(
            "repl", goal="owner mapping")
        control = PlanControl.from_nodes(
            (
                PlanNode(
                    id="plan", objective="Plan", status=PlanNodeStatus.COMPLETED,
                    owner="planner", evidence_refs=("read:1",)),
                PlanNode(
                    id="explore", objective="Explore",
                    status=PlanNodeStatus.PENDING,
                    owner="subagent:Explore", depends_on=("plan",)),
                PlanNode(
                    id="verify", objective="Verify",
                    status=PlanNodeStatus.PENDING,
                    owner="verifier", depends_on=("explore",)),
            ),
            mode=PlanControlMode.PLANNER_EXECUTOR,
            trigger_fact="owner mapping",
        )
        loop.tool_context = dc_replace(
            loop.tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )
        wire_plan_workflow_driver(
            runtime, task_runtime, tmp_path, subagents=fake)
        first = await runtime.dispatch_plan_workflow()
        assert first is not None
        node = next(n for n in first.nodes if n.id == "explore")
        assert node.runtime_task_id
        await task_runtime.wait(node.runtime_task_id)
        assert fake.definitions == ["Explore"]

    asyncio.run(scenario())


def test_plan_revision_change_cancels_stale_node_executions() -> None:
    async def scenario() -> None:
        runtime = _FakeRuntime()
        runtime.cancel_succeeds = True
        exporter = InMemoryMetricExporter()
        executions = InMemoryWorkflowNodeExecutionStore()
        runner = LocalWorkflowRunner(
            cast(RuntimeTaskRuntimePort, runtime),
            run_id="task-parent",
            binding_store=InMemoryWorkflowCheckpointBindingStore(),
            execution_store=executions,
            submission_factory=_factory(),
            executors={"inspect": _RecordingExecutor()},
            metric_exporter=exporter,
        )
        first_plan = PlanControl.from_nodes(
            (
                PlanNode(id="inspect", objective="Inspect v1"),
            ),
            mode=PlanControlMode.TODO,
            trigger_fact="initial",
        )
        first = await runner.run_once(first_plan)
        first_execution = first.executions[0]
        assert first_execution.runtime_task_id
        revised_plan = first_plan.revise(
            (PlanNode(id="inspect", objective="Inspect v2"),),
            trigger_fact="scope changed",
        )
        await runner.run_once(revised_plan)
        stale = executions.for_node(
            "task-parent", first_plan.revision.revision_id, "inspect")
        assert stale is not None
        assert stale.status is WorkflowNodeExecutionStatus.CANCELLED
        assert stale.metadata["stale_plan_revision"] == (
            first_plan.revision.revision_id)
        assert stale.metadata["stale_revision_cleanup"] == "cancelled"
        assert runtime.states[first_execution.runtime_task_id].status is (
            RuntimeTaskStatus.CANCELLED)
        assert exporter.counter_value(
            "krelcode.workflow.stale_revision_cleanups",
            {"outcome": "cancelled"},
        ) >= 1

    asyncio.run(scenario())


def test_node_context_isolation_routes_to_inline_subagent_and_fail_closed(
    tmp_path,
) -> None:
    from dataclasses import replace as dc_replace
    from types import SimpleNamespace

    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
    from krelcode.scheduling.bootstrap.application_stages.core_execution import wire_plan_workflow_driver
    from krelcode.decision.llm.providers.mock import MockProvider
    from krelcode.execution.safety.policy import AllowAllPolicy
    from krelcode.execution.safety.tool_context import ToolContext
    from krelcode.execution.tools.registry import ToolRegistry

    class _FakeSubagents:
        def __init__(self) -> None:
            self.definitions: list[str] = []
            self._handles: dict[str, object] = {}

        async def spawn(self, task, *, definition="", inline=False):
            assert inline is True
            self.definitions.append(definition)
            agent_id = f"a{len(self.definitions)}"
            handle = SimpleNamespace(
                id=agent_id, error=None, result=f"isolated:{task}")
            self._handles[agent_id] = handle
            return handle

        async def wait(self, agent_id, timeout=None):
            del timeout
            return self._handles[agent_id]

    async def scenario() -> None:
        loop = AgentLoop(
            llm=MockProvider(scripted=[]),
            registry=ToolRegistry(),
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        task_runtime = LocalTaskRuntime(state_path=tmp_path / "tasks.json")
        runtime = AgentRuntime(loop, task_runtime=task_runtime)
        loop.application_request = ApplicationRequestFactory.from_input_source(
            "repl", goal="context isolation")
        control = PlanControl.from_nodes(
            (
                PlanNode(
                    id="plan", objective="Plan", status=PlanNodeStatus.COMPLETED,
                    owner="planner", evidence_refs=("read:1",)),
                PlanNode(
                    id="isolated", objective="Isolated work",
                    status=PlanNodeStatus.PENDING, owner="executor",
                    depends_on=("plan",), context_isolation="isolated"),
                PlanNode(
                    id="verify", objective="Verify", status=PlanNodeStatus.PENDING,
                    owner="verifier", depends_on=("isolated",)),
            ),
            mode=PlanControlMode.PLANNER_EXECUTOR,
            trigger_fact="context isolation",
        )
        loop.tool_context = dc_replace(
            loop.tool_context,
            plan_control=control,
            plan_control_mode=control.mode,
        )
        fake = _FakeSubagents()
        wire_plan_workflow_driver(
            runtime, task_runtime, tmp_path, subagents=fake)
        first = await runtime.dispatch_plan_workflow()
        assert first is not None
        node = next(n for n in first.nodes if n.id == "isolated")
        assert node.runtime_task_id
        await task_runtime.wait(node.runtime_task_id)
        assert fake.definitions == ["general-purpose"]

        # 无 subagent manager 时 isolated 节点必须 fail-closed 并给出可见错误
        second_runtime = AgentRuntime(loop, task_runtime=task_runtime)
        pending_control = PlanControl.from_nodes(
            (
                PlanNode(
                    id="plan", objective="Plan", status=PlanNodeStatus.COMPLETED,
                    owner="planner", evidence_refs=("read:1",)),
                PlanNode(
                    id="isolated", objective="Isolated work v2",
                    status=PlanNodeStatus.PENDING, owner="executor",
                    depends_on=("plan",), context_isolation="isolated"),
                PlanNode(
                    id="verify", objective="Verify", status=PlanNodeStatus.PENDING,
                    owner="verifier", depends_on=("isolated",)),
            ),
            mode=PlanControlMode.PLANNER_EXECUTOR,
            trigger_fact="no subagents",
        )
        loop.tool_context = dc_replace(
            loop.tool_context,
            plan_control=pending_control,
            plan_control_mode=pending_control.mode,
        )
        wire_plan_workflow_driver(second_runtime, task_runtime, tmp_path)
        isolated_plan = await second_runtime.dispatch_plan_workflow()
        assert isolated_plan is not None
        failing = next(
            n for n in isolated_plan.nodes if n.id == "isolated")
        assert failing.runtime_task_id
        try:
            await task_runtime.wait(failing.runtime_task_id)
        except Exception:
            pass
        state = task_runtime.inspect(failing.runtime_task_id)
        assert state.status is RuntimeTaskStatus.FAILED
        detail = state.error or (
            state.error_info.message if state.error_info is not None else "")
        assert "context_isolation" in detail

    asyncio.run(scenario())


def test_node_execution_constraints_applied_to_runtime_task(tmp_path) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(max_concurrency=2)
        executor = _RecordingExecutor()
        plan = PlanControl.from_nodes(
            (
                PlanNode(
                    id="bounded", objective="Bounded work",
                    max_attempts=3, timeout_seconds=60.0,
                    max_steps=5, max_tokens=1000),
            ),
            mode=PlanControlMode.TODO,
            trigger_fact="constraints test",
        )
        runner = LocalWorkflowRunner(
            runtime,
            run_id="task-bounded",
            binding_store=InMemoryWorkflowCheckpointBindingStore(),
            execution_store=InMemoryWorkflowNodeExecutionStore(),
            submission_factory=_factory(),
            executors={"bounded": executor},
        )
        cycle = await runner.run_once(plan)
        execution = cycle.executions[0]
        assert execution.runtime_task_id
        spec = runtime.task(execution.runtime_task_id)
        assert spec.retry_policy.max_attempts == 3
        assert spec.retry_policy.retry_on_failure is True
        assert spec.application.budget.max_steps == 5
        assert spec.application.budget.max_tokens == 1000
        assert spec.deadline_at is not None
        assert spec.deadline_at > time.time() + 50
        await runtime.wait(execution.runtime_task_id)

    asyncio.run(scenario())


def test_runtime_write_conflict_defers_overlapping_ready_node(tmp_path) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(max_concurrency=2)
        executor = _RecordingExecutor()
        exporter = InMemoryMetricExporter()
        plan = PlanControl.from_nodes(
            (
                PlanNode(
                    id="plan", objective="Plan", status=PlanNodeStatus.COMPLETED,
                    owner="planner", evidence_refs=("read:1",)),
                PlanNode(
                    id="a", objective="Edit A", status=PlanNodeStatus.PENDING,
                    owner="executor", depends_on=("plan",),
                    write_paths=("src/x.py",)),
                PlanNode(
                    id="b", objective="Edit B", status=PlanNodeStatus.PENDING,
                    owner="executor", depends_on=("plan",),
                    write_paths=("src/x.py",)),
                PlanNode(
                    id="verify", objective="Verify", status=PlanNodeStatus.PENDING,
                    owner="verifier", depends_on=("a", "b")),
            ),
            mode=PlanControlMode.PLANNER_EXECUTOR,
            trigger_fact="write conflict",
        )
        runner = LocalWorkflowRunner(
            runtime,
            run_id="task-write-conflict",
            binding_store=InMemoryWorkflowCheckpointBindingStore(),
            execution_store=InMemoryWorkflowNodeExecutionStore(),
            submission_factory=_factory(),
            executors={"a": executor, "b": executor},
            metric_exporter=exporter,
        )
        first = await runner.run_once(plan)
        node_ids = {item.node_id for item in first.executions}
        assert node_ids == {"a"}, f"重叠写路径的 b 应延后提交: {node_ids}"
        assert exporter.counter_value(
            "krelcode.workflow.write_conflicts", {"outcome": "deferred"},
        ) == 1
        first_a = first.executions[0]
        await runtime.wait(first_a.runtime_task_id)
        second = await runner.run_once(plan)
        by_node = {item.node_id: item for item in second.executions}
        assert by_node["a"].status is WorkflowNodeExecutionStatus.COMPLETED
        assert "b" in by_node
        assert by_node["b"].runtime_task_id
        await runtime.wait(by_node["b"].runtime_task_id)

    asyncio.run(scenario())
