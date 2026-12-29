"""L4 workflow cascade decisions: fail-fast, sibling cancel, downstream block."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Mapping, Sequence, cast

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.plan import (
    PlanDependencyPolicy,
    PlanNode,
    PlanNodeStatus,
)
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_ports import (
    RuntimeTaskExecutorPort,
    RuntimeTaskRuntimePort,
)
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.runtime_task import (
    AcceptanceContractReference,
    RuntimeTask,
    TaskSubmission,
    acceptance_contract_digest,
)
from krelcode.contracts.workflow_execution import (
    WorkflowBranchCancellationStatus,
    WorkflowCascadePolicy,
    WorkflowNodeExecutionStatus,
    plan_workflow_cascade,
)
from krelcode.decision.governance.authority_lifecycle import (
    InMemoryWorkflowCheckpointBindingStore,
)
from krelcode.scheduling.runtime.execution import (
    InMemoryWorkflowNodeExecutionStore,
    LocalWorkflowRunner,
)
from krelcode.observability.metric_export import InMemoryMetricExporter


class _Factory:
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
            "headless", goal=node.objective,
            metadata={"workflow_node_id": node.id})
        task = RuntimeTask(
            turn_id=f"turn:{node.id}", message=node.objective,
            application=application)
        return TaskSubmission(
            name=node.objective,
            task=task,
            acceptance_ref=AcceptanceContractReference(
                contract_id=f"acceptance:{node.id}",
                digest=acceptance_contract_digest(application.acceptance)),
            resume_on_restart=True,
        )


class _Runtime:
    def __init__(self) -> None:
        self.states: dict[str, RuntimeTaskState] = {}
        self.cancelled: list[str] = []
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
        self.states[task_id] = replace(
            state, status=RuntimeTaskStatus.CANCELLED, updated_at=time.time())
        self.cancelled.append(task_id)
        return True

    def record_event(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
    ) -> object:
        self.events.append((task_id, event_type, payload))
        return SimpleNamespace(sequence=len(self.events))


def test_workflow_runner_cancels_siblings_and_blocks_downstream_on_failure() -> None:
    async def scenario() -> None:
        runtime = _Runtime()
        exporter = InMemoryMetricExporter()
        runner = LocalWorkflowRunner(
            cast(RuntimeTaskRuntimePort, runtime),
            run_id="run-cascade",
            binding_store=InMemoryWorkflowCheckpointBindingStore(),
            execution_store=InMemoryWorkflowNodeExecutionStore(),
            submission_factory=cast(object, _Factory()),
            executors={"a": object(), "b": object(), "join": object()},
            metric_exporter=exporter,
        )
        control = PlanControl.from_nodes(
            (
                PlanNode(
                    id="root", objective="Root", owner="planner",
                    status=PlanNodeStatus.COMPLETED,
                    evidence_refs=("fixture:root",)),
                PlanNode(
                    id="a", objective="A", owner="executor",
                    parallel_group="g1", depends_on=("root",)),
                PlanNode(
                    id="b", objective="B", owner="executor",
                    parallel_group="g1", depends_on=("root",)),
                PlanNode(
                    id="join", objective="Join", owner="verifier",
                    depends_on=("a", "b")),
            ),
            mode="planner_executor",
            trigger_fact="cascade",
        )
        control = replace(control, metadata={
            **dict(control.metadata),
            "workflow_failure_policy": "cancel_siblings",
        })
        started = await runner.run_once(control)
        a_exec = next(item for item in started.executions if item.node_id == "a")
        b_exec = next(item for item in started.executions if item.node_id == "b")
        runtime.states[a_exec.runtime_task_id] = replace(
            runtime.states[a_exec.runtime_task_id],
            status=RuntimeTaskStatus.FAILED,
            updated_at=time.time(),
        )
        cycled = await runner.run_once(started.plan)
        nodes = {node.id: node for node in cycled.plan.nodes}
        assert nodes["a"].status is PlanNodeStatus.FAILED
        assert nodes["b"].status is PlanNodeStatus.CANCELLED
        assert nodes["join"].status is PlanNodeStatus.BLOCKED
        assert "downstream of failed node: a" in nodes["join"].cancel_reason
        cancellation = next(
            item for item in cycled.cancellations
            if item.branch_node_id == "b")
        assert cancellation.status is WorkflowBranchCancellationStatus.CANCELLED
        assert runtime.cancelled == [b_exec.runtime_task_id]
        assert exporter.counter_value(
            "krelcode.workflow.cascade_decisions",
            {"policy": "cancel_siblings", "outcome": "blocked"},
        ) == 1
        assert exporter.counter_value(
            "krelcode.workflow.branch_cancellations",
            {"policy": "cancel_siblings", "outcome": "cancelled"},
        ) == 1

    asyncio.run(scenario())


def _nodes() -> tuple[PlanNode, ...]:
    return (
        PlanNode(
            id="build-a", objective="Build A", parallel_group="g1",
            status=PlanNodeStatus.FAILED),
        PlanNode(
            id="build-b", objective="Build B", parallel_group="g1",
            status=PlanNodeStatus.IN_PROGRESS),
        PlanNode(
            id="build-c", objective="Build C", parallel_group="g2",
            status=PlanNodeStatus.IN_PROGRESS),
        PlanNode(
            id="join", objective="Join", depends_on=("build-a", "build-b"),
            status=PlanNodeStatus.PENDING),
        PlanNode(
            id="publish", objective="Publish", depends_on=("join",),
            status=PlanNodeStatus.PENDING),
        PlanNode(
            id="optional", objective="Optional", depends_on=("build-a",),
            dependency_policy=PlanDependencyPolicy.ANY_SUCCESS,
            status=PlanNodeStatus.PENDING),
    )


def test_continue_blocks_only_impossible_downstream_not_any_success() -> None:
    decision = plan_workflow_cascade(
        failed_node_ids=("build-a",),
        nodes=_nodes(),
        in_flight_node_ids=("build-b", "build-c"),
        policy=WorkflowCascadePolicy.CONTINUE,
    )
    assert decision.policy is WorkflowCascadePolicy.CONTINUE
    assert decision.cancel_node_ids == ()
    # ALL_SUCCESS join and its ALL_SUCCESS descendant are blocked; ANY_SUCCESS
    # optional node remains runnable.
    assert decision.block_node_ids == ("join", "publish")
    assert decision.preserve_partial_result is True
    assert "failed=build-a" in decision.reason


def test_cancel_siblings_cancels_only_same_parallel_group() -> None:
    decision = plan_workflow_cascade(
        failed_node_ids=("build-a",),
        nodes=_nodes(),
        in_flight_node_ids=("build-b", "build-c"),
        policy=WorkflowCascadePolicy.CANCEL_SIBLINGS,
    )
    assert decision.cancel_node_ids == ("build-b",)
    assert decision.block_node_ids == ("join", "publish")


def test_fail_fast_cancels_all_inflight_and_keeps_partial_results() -> None:
    decision = plan_workflow_cascade(
        failed_node_ids=("build-a",),
        nodes=_nodes(),
        in_flight_node_ids=("build-b", "build-c"),
        policy=WorkflowCascadePolicy.FAIL_FAST,
        compensation_required=True,
    )
    assert decision.cancel_node_ids == ("build-b", "build-c")
    assert decision.block_node_ids == ("join", "publish")
    assert decision.compensation_required is True
    assert decision.preserve_partial_result is True


def test_all_terminal_downstream_blocks_only_when_min_success_impossible() -> None:
    nodes = (
        PlanNode(id="a", objective="A", status=PlanNodeStatus.FAILED),
        PlanNode(
            id="done", objective="Done", status=PlanNodeStatus.COMPLETED),
        PlanNode(
            id="join-possible", objective="Possible", depends_on=("a",),
            dependency_policy=PlanDependencyPolicy.ALL_TERMINAL,
            min_successful_dependencies=0,
            status=PlanNodeStatus.PENDING),
        PlanNode(
            id="join-impossible", objective="Impossible",
            depends_on=("a",),
            dependency_policy=PlanDependencyPolicy.ALL_TERMINAL,
            min_successful_dependencies=1,
            status=PlanNodeStatus.PENDING),
    )
    decision = plan_workflow_cascade(
        failed_node_ids=("a",), nodes=nodes,
        policy=WorkflowCascadePolicy.CONTINUE,
    )
    assert decision.block_node_ids == ("join-impossible",)
