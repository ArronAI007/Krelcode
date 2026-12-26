"""Steering directives, Action interrupts and recovery preflight."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from krelcode.decision.agent.turn.entry.steering_queue import SteeringQueue
from krelcode.decision.agent.turn.entry.steering_runtime import project_recovery_directives
from krelcode.decision.agent.turn.entry.query_executor import LoopTurnExecutor
from krelcode.decision.agent.turn.entry.runtime_adapter import AgentLoopTurnAdapter
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.directives import DirectiveKind, DirectivePriority
from krelcode.contracts.directives_derivation import directive_from_text
from krelcode.contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentInstance,
    EnvironmentKind,
)
from krelcode.contracts.plan import PlanApprovalStatus, PlanControlMode, PlanNode
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_lifecycle import TaskContinuation, TaskRecoveryCheck, TaskRecoveryDecision
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.core.events import SideEffectConfirmationRequired
from krelcode.core.messages import Message, SteeringInput, ToolCall
from krelcode.decision.llm.base import ProviderCapabilities, StreamFinished
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.recovery_control import prepare_and_verify_recovery
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.session.continuation import SessionContinuationAdapter
from krelcode.state.session.recovery_resources import RuntimeResourceInventory
from krelcode.state.session.task_recovery import SessionTaskRecoveryVerifier
from krelcode.contracts.tool import ToolResult
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


class SlowTool:
    name = "slow"
    description = "slow test action"
    parameters = {
        "type": "object",
        "properties": {"seconds": {"type": "number"}},
    }

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def execute(self, args: dict[str, object], ctx: ToolContext) -> ToolResult:
        self.started.set()
        await asyncio.sleep(float(args.get("seconds", 30)))
        return ToolResult(content="finished")


class ToolThenFinalProvider:
    name = "tool-then-final"
    model = "m"
    capabilities = ProviderCapabilities()

    async def stream(self, messages: list[Message], tools: object = None):
        assistant_turns = sum(
            1 for message in messages if message.role == "assistant")
        if assistant_turns == 0:
            message = Message.assistant(tool_calls=[
                ToolCall("call-1", "slow", {"seconds": 30}),
            ])
        else:
            message = Message.assistant("completed")
        yield StreamFinished(
            message=message,
            finish_reason="stop",
            usage={},
        )


def make_loop(tmp_path: Path, tool: SlowTool) -> AgentLoop:
    return AgentLoop(
        llm=ToolThenFinalProvider(),
        registry=ToolRegistry([tool]),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )


def test_steering_queue_orders_priority_and_applies_supersedes() -> None:
    queue = SteeringQueue()
    normal = directive_from_text(
        "normal", priority=DirectivePriority.NORMAL)
    urgent = directive_from_text(
        "urgent", priority=DirectivePriority.URGENT)
    high = directive_from_text(
        "high", priority=DirectivePriority.HIGH)
    queue.put_nowait(SteeringInput(normal.text, directive=normal))
    queue.put_nowait(SteeringInput(urgent.text, directive=urgent))
    queue.put_nowait(SteeringInput(high.text, directive=high))

    first = queue.get_nowait()
    second = queue.get_nowait()
    third = queue.get_nowait()

    assert first.text == "urgent"
    assert second.text == "high"
    assert third.text == "normal"

    replacement = replace(
        directive_from_text(
            "replacement",
            priority=DirectivePriority.URGENT,
        ),
        supersedes=(normal.directive_id,),
    )
    queue.put_nowait(SteeringInput(normal.text, directive=normal))
    queue.put_nowait(SteeringInput(
        replacement.text, directive=replacement))

    assert queue.qsize() == 1
    queued = queue.get_nowait()
    assert queued.text == "replacement"


def test_control_directives_dispatch_to_stop_pause_and_cancel(
    tmp_path: Path,
) -> None:
    async def stop_scenario() -> None:
        tool = SlowTool()
        runtime = AgentRuntime(
            make_loop(tmp_path, tool),
            task_runtime=LocalTaskRuntime(),
        )
        task = runtime.start_turn("stop the action")
        await tool.started.wait()
        runtime.steer("stop current action", kind=DirectiveKind.STOP_ACTION)
        assert await task == "completed"
        state = runtime.inspect_task()
        assert state is not None
        events = runtime.task_events(state.task_id)
        assert any(
            item.get("event_type") == "task_control_completed"
            for item in events
        )

    async def pause_then_cancel() -> None:
        async def wait_for_status(runtime: AgentRuntime, expected: str) -> None:
            for _ in range(100):
                state = runtime.inspect_task()
                if state is not None and state.status.value == expected:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(f"task did not reach {expected}")

        for kind, expected in (
            (DirectiveKind.PAUSE_TASK, "paused"),
            (DirectiveKind.CANCEL_TASK, "cancelled"),
        ):
            tool = SlowTool()
            runtime = AgentRuntime(
                make_loop(tmp_path, tool),
                task_runtime=LocalTaskRuntime(),
            )
            task = runtime.start_turn(kind.value)
            await tool.started.wait()
            runtime.steer(kind.value, kind=kind)
            await wait_for_status(runtime, expected)
            state = runtime.inspect_task()
            assert state is not None
            assert state.status.value == expected
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def scenario() -> None:
        await stop_scenario()
        await pause_then_cancel()

    asyncio.run(scenario())


def test_recovery_projects_pending_steering_before_context_restore(
    tmp_path: Path,
) -> None:
    node = PlanNode(id="node-1", objective="change production")
    plan = PlanControl.from_nodes((node,))
    directive = replace(
        directive_from_text(
            "narrow to tests",
            kind=DirectiveKind.NARROW_SCOPE,
        ),
        target_plan_node_ids=("node-1",),
    )
    continuation = TaskContinuation(
        objective="resume projected plan",
        plan=plan.as_dict(),
        directives=(directive.to_dict(),),
    )

    projected = project_recovery_directives(continuation)

    projected_directive = projected.directives[0]
    assert projected_directive["status"] == "applied"
    assert projected_directive["application"]["evidence"][
        "recovered_before_context_restore"]
    projected_plan = PlanControl.from_mapping(projected.plan)
    assert (
        projected_plan.revision.parent_revision_id
        == PlanControl.from_mapping(continuation.plan).revision.revision_id
    )
    assert projected_plan.nodes[0].status.value == "cancelled"

    loop = AgentLoop(
        llm=ToolThenFinalProvider(),
        registry=ToolRegistry([]),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    SessionContinuationAdapter(loop)._restore_applied_directives(projected)
    assert any(
        "narrow to tests" in (message.content or "")
        for message in loop.history
    )
    assert loop.tool_context.plan_control is not None
    assert (
        loop.tool_context.plan_control.revision.revision_id
        == projected_plan.revision.revision_id
    )


def test_runtime_resource_inventory_collects_and_verifies_resources() -> None:
    class Job:
        job_id = "job-1"
        running = True

    class Jobs:
        def list_jobs(self):
            return (Job(),)

    class Handle:
        status = "running"

    class Agents:
        def active_ids(self):
            return ("agent-1",)

        def get(self, agent_id: str):
            return Handle() if agent_id == "agent-1" else None

    class MCP:
        def status(self):
            return ({"name": "github", "alive": True},)

    class Browser:
        session_ids = ("browser-1",)

    inventory = RuntimeResourceInventory(
        shell_jobs=Jobs(),
        subagents=Agents(),
        mcp=MCP(),
        browser=Browser(),
    )

    active = inventory.active_ids()
    result = inventory.verify(active)

    assert set(active) == {
        "job:job-1",
        "subagent:agent-1",
        "mcp:github",
        "browser:browser-1",
    }
    assert set(result["existing"]) == set(active)
    assert not result["missing"]
    assert not result["unknown"]


def test_recovery_context_binds_environment_before_preflight(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target-environment"
    target.mkdir()
    environment = EnvironmentInstance(
        instance_id="env-1",
        contract_digest="",
        kind=EnvironmentKind.LOCAL_WORKSPACE,
        state="ready",
        workspace_root=str(target),
        backend="local",
        capabilities=EnvironmentCapabilities(
            backend="local",
            kind=EnvironmentKind.LOCAL_WORKSPACE,
        ),
    )
    loop = AgentLoop(
        llm=ToolThenFinalProvider(),
        registry=ToolRegistry([]),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    executor = LoopTurnExecutor(
        AgentLoopTurnAdapter(loop),
        session_id="session-1",
    )
    task = RuntimeTask(
        turn_id="turn-bind",
        message="bind",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="bind environment",
        ),
        environment=environment,
    )

    executor.bind_recovery_context(task)
    try:
        assert loop.tool_context.workspace_root == target
    finally:
        executor.clear_recovery_context()
    assert loop.tool_context.workspace_root == tmp_path


def test_runtime_preflight_runs_after_executor_binding() -> None:
    observed: list[bool] = []

    class BinderExecutor(RuntimeTaskExecutorPort):
        bound = False

        async def execute(self, task: RuntimeTask) -> str:
            return "unused"

        def bind_recovery_context(self, task: RuntimeTask) -> None:
            self.bound = True

        def clear_recovery_context(self) -> None:
            self.bound = False

    class Verifier:
        def __init__(self, executor: BinderExecutor) -> None:
            self.executor = executor

        async def verify(self, task, state, continuation):
            observed.append(self.executor.bound)
            return TaskRecoveryDecision(
                allowed=True,
                continuation=continuation,
            )

    executor = BinderExecutor()
    runtime = LocalTaskRuntime(recovery_verifier=Verifier(executor))
    task = RuntimeTask(
        turn_id="turn-order",
        message="verify ordering",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="verify ordering",
        ),
    )
    state = RuntimeTaskState(
        task_id="task-order",
        turn_id=task.turn_id,
        status="interrupted",
    )

    decision = asyncio.run(prepare_and_verify_recovery(
        runtime, state.task_id, task, state, executor))

    assert decision.allowed
    assert observed == [True]
    assert executor.bound is False


def test_action_interrupt_preserves_task_and_records_audit_event(
    tmp_path: Path,
) -> None:
    tool = SlowTool()
    loop = make_loop(tmp_path, tool)
    confirmations: list[SideEffectConfirmationRequired] = []
    loop.bus.subscribe(
        lambda event: confirmations.append(event)
        if isinstance(event, SideEffectConfirmationRequired) else None)
    runtime = AgentRuntime(
        loop,
        task_runtime=LocalTaskRuntime(),
    )

    async def scenario() -> None:
        task = runtime.start_turn("run slow action")
        await tool.started.wait()
        request = await runtime.interrupt_current_action(
            "operator stopped this action",
            operator="alice",
        )
        assert request.action_id
        assert await task == "completed"
        state = runtime.inspect_task()
        assert state is not None
        assert state.status.value == "completed"
        assert confirmations
        assert any(
            item.status is SideEffectStatus.UNKNOWN
            for item in state.side_effects
        )
        effect = next(
            item for item in state.side_effects
            if item.status is SideEffectStatus.UNKNOWN
        )
        assert runtime.reconcile_side_effect(
            effect.effect_id,
            "not_applied",
            evidence={"observed": "not submitted"},
        ) is False
        assert runtime.reconcile_side_effect(
            effect.effect_id,
            "not_applied",
            evidence={"observed": "not submitted"},
            preflight={"confirmed": True},
        ) is True
        task_id = request.task_id
        events = runtime.task_events(task_id)
        event_types = {str(item.get("event_type") or "") for item in events}
        assert "interrupt_requested" in event_types
        assert "interrupt_acknowledged" in event_types

    asyncio.run(scenario())


def test_steering_directive_has_sequence_and_application_event(
    tmp_path: Path,
) -> None:
    tool = SlowTool()
    runtime = AgentRuntime(
        make_loop(tmp_path, tool),
        task_runtime=LocalTaskRuntime(),
    )

    async def scenario() -> None:
        task = runtime.start_turn("run with steering")
        await tool.started.wait()
        runtime.steer(
            "only change tests",
            kind=DirectiveKind.NARROW_SCOPE,
        )
        await runtime.interrupt_current_action("allow steering safe point")
        assert await task == "completed"
        state = runtime.inspect_task()
        assert state is not None
        events = runtime.task_events(state.task_id)
        directives = [
            item["payload"]["directive"]
            for item in events
            if item.get("event_type") == "task_directive"
        ]
        applications = [
            item["payload"]["application"]
            for item in events
            if item.get("event_type") == "directive_applied"
        ]
        assert directives and directives[0]["sequence"] > 0
        assert applications
        assert applications[0]["status"] == "applied"

    asyncio.run(scenario())


def test_recovery_preflight_checks_plan_catalog_and_resources(
    tmp_path: Path,
) -> None:
    loop = AgentLoop(
        llm=ToolThenFinalProvider(),
        registry=ToolRegistry([]),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    pending_directive = directive_from_text(
        "replace the plan",
        kind=DirectiveKind.REPLACE_PLAN,
    )
    plan = PlanControl.empty(PlanControlMode.PLAN_MODE).with_approval(
        PlanApprovalStatus.PENDING)
    continuation = TaskContinuation(
        objective="inspect durable task",
        plan=plan.as_dict(),
        directives=(pending_directive.to_dict(),),
        active_resources=("job:1", "browser:2"),
        metadata={"tool_catalog_digest": "stale-catalog-digest"},
    )
    task = RuntimeTask(
        turn_id="turn-recovery",
        message="inspect durable task",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="inspect durable task",
        ),
    )
    state = RuntimeTaskState(
        task_id="task-recovery",
        turn_id=task.turn_id,
        status="interrupted",
    )
    verifier = SessionTaskRecoveryVerifier(
        loop,
        resource_verifier=lambda resources: {
            "job:1": True,
            "browser:2": False,
        },
    )

    decision = asyncio.run(verifier.verify(task, state, continuation))

    failed = {item.code for item in decision.checks if not item.passed}
    assert failed >= {"plan", "tool_catalog", "resources"}
    steering = next(item for item in decision.checks if item.code == "steering")
    assert steering.passed
    assert isinstance(steering, TaskRecoveryCheck)


def test_resume_requeues_only_pending_directives(tmp_path: Path) -> None:
    loop = AgentLoop(
        llm=ToolThenFinalProvider(),
        registry=ToolRegistry([]),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    pending = directive_from_text("narrow to tests")
    applied = replace(
        directive_from_text("already applied"),
        status="applied",
    )
    adapter = SessionContinuationAdapter(loop)
    adapter._requeue_pending_directives(TaskContinuation(
        objective="resume",
        directives=(
            pending.to_dict(),
            applied.to_dict(),
        ),
    ))

    queued = loop.steering_queue.get_nowait()
    assert queued.text == "narrow to tests"
    assert getattr(queued.directive, "directive_id") == pending.directive_id
    assert loop.steering_queue.empty()
