"""Steering directives, Action interrupts and recovery preflight."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

from krelcode.agent.loop import AgentLoop
from krelcode.agent.runtime import AgentRuntime
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.directives import (
    DirectiveKind,
    directive_from_text,
)
from krelcode.contracts.plan import (
    PlanApprovalStatus,
    PlanControl,
    PlanControlMode,
)
from krelcode.contracts.runtime import RuntimeTask, RuntimeTaskState
from krelcode.contracts.task_lifecycle import (
    TaskContinuation,
    TaskRecoveryCheck,
)
from krelcode.core.messages import Message, ToolCall
from krelcode.llm.base import ProviderCapabilities, StreamFinished
from krelcode.runtime.execution import LocalTaskRuntime
from krelcode.safety.policy import AllowAllPolicy
from krelcode.session.continuation import SessionContinuationAdapter
from krelcode.session.task_recovery import SessionTaskRecoveryVerifier
from krelcode.tools.base import ToolContext, ToolResult
from krelcode.tools.registry import ToolRegistry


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


def test_action_interrupt_preserves_task_and_records_audit_event(
    tmp_path: Path,
) -> None:
    tool = SlowTool()
    runtime = AgentRuntime(
        make_loop(tmp_path, tool),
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
