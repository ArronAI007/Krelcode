"""Step boundary, progress checkpoints and compensation transaction."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

from krelcode.contracts.side_effects import (
    SideEffectStatus,
    TaskSideEffectRecord,
)
from krelcode.contracts.recovery_actions import (
    TaskRecoveryAction,
    plan_compensation_transaction,
)
from krelcode.decision.agent.turn.replay.cancel_budget import finish_cancel_turn
from krelcode.decision.agent.turn.replay.progress import (
    StepBoundaryAction,
    evaluate_step_boundary,
    save_progress_checkpoint,
)
from krelcode.decision.agent.turn.tool.side_effect_runtime import (
    run_compensation_transaction,
)


def _effect(
    effect_id: str,
    status: SideEffectStatus,
    *,
    auto: bool = True,
    tool: str = "undo_step",
) -> TaskSideEffectRecord:
    return TaskSideEffectRecord(
        effect_id=effect_id,
        task_id="task-1",
        kind="external_state",
        resource="repo",
        status=status,
        metadata={
            "auto_compensate": auto,
            "compensation_tool": tool,
            "compensation_arguments": {"target": effect_id},
        },
    )


def test_step_boundary_guard_checks_cancel_loop_cap_and_timeout() -> None:
    cancelled = evaluate_step_boundary(
        step=1, max_steps=3, cancelled=True, action_only=False)
    assert cancelled.action is StepBoundaryAction.CANCELLED
    assert cancelled.checkpoint_trigger == "cancelled"

    action_only = evaluate_step_boundary(
        step=1, max_steps=3, cancelled=True, action_only=True)
    assert action_only.action is StepBoundaryAction.CONTINUE

    capped = evaluate_step_boundary(step=4, max_steps=3)
    assert capped.action is StepBoundaryAction.MAX_STEPS
    assert capped.checkpoint_trigger == "max_steps"

    timed_out = evaluate_step_boundary(
        step=1, max_steps=3, elapsed_seconds=12.0, timeout_seconds=10.0)
    assert timed_out.action is StepBoundaryAction.TIMED_OUT
    assert timed_out.checkpoint_trigger == "timeout"
    assert timed_out.detail["timeout_seconds"] == 10.0

    ok = evaluate_step_boundary(
        step=2, max_steps=3, elapsed_seconds=2.0, timeout_seconds=10.0)
    assert ok.action is StepBoundaryAction.CONTINUE


def test_cancel_finish_saves_progress_checkpoint_and_events() -> None:
    calls: list[str] = []
    events: list[object] = []

    class Coordinator:
        async def capture_progress(self, *, phase, turn_id, include_workspace):
            calls.append(f"checkpoint:{phase}:{include_workspace}")
            return "ctx-1"

    class Signal:
        def cancel(self, reason="用户中止", *, action_only=False):
            calls.append("signal")

    class State:
        async def fail(self, reason, error):
            calls.append("state_fail")

    class Host:
        _turn_abort_signal = Signal()
        context_checkpoint_coordinator = Coordinator()

        def _repair_after_cancel(self):
            calls.append("repair")

        def cancel_finish_budget_seconds(self):
            return 2.0

        async def _emit(self, event):
            events.append(event)
            calls.append("emit")

    class Runner:
        host = Host()
        state = State()
        turn_id = "turn-1"
        task_id = "task-1"

    residual = asyncio.run(finish_cancel_turn(Runner()))
    assert residual == ""
    assert calls[0] == "signal"
    assert calls[1] == "repair"
    assert calls[2] == "checkpoint:cancelled:True"
    assert "state_fail" in calls
    assert events


def test_save_progress_checkpoint_returns_id_and_is_fail_visible() -> None:
    class Coordinator:
        async def capture_progress(self, *, phase, turn_id, include_workspace):
            assert phase == "step_success"
            assert turn_id == "turn-1"
            assert include_workspace is False
            return "ckpt-1"

    class Host:
        context_checkpoint_coordinator = Coordinator()

    async def scenario():
        host = Host()
        assert await save_progress_checkpoint(
            host, "turn-1", "step_success", include_workspace=False
        ) == "ckpt-1"

        class BrokenCoordinator:
            async def capture_progress(self, **kwargs):
                raise RuntimeError("disk full")

        errors = []

        async def emit(event):
            errors.append(event)

        broken = type("BrokenHost", (), {
            "context_checkpoint_coordinator": BrokenCoordinator(),
            "_emit": staticmethod(emit),
        })()
        assert await save_progress_checkpoint(
            broken, "turn-1", "failed", include_workspace=True) == ""
        assert errors and "progress checkpoint failed" in errors[0].error

    asyncio.run(scenario())


def test_compensation_plan_is_reverse_order_and_fail_closed() -> None:
    plan = plan_compensation_transaction((
        _effect("e1", SideEffectStatus.COMMITTED),
        _effect("e2", SideEffectStatus.COMMITTED, auto=False),
        _effect("e3", SideEffectStatus.COMPENSATED),
        _effect("e4", SideEffectStatus.UNKNOWN),
    ))
    assert [item.effect_id for item in plan] == ["e4", "e3", "e2", "e1"]
    by_id = {item.effect_id: item for item in plan}
    assert by_id["e1"].action is TaskRecoveryAction.COMPENSATE
    assert by_id["e1"].tool_name == "undo_step"
    assert by_id["e1"].arguments == {"target": "e1"}
    assert by_id["e2"].action is TaskRecoveryAction.REQUEST_USER
    assert by_id["e2"].requires_user is True
    assert by_id["e3"].action is TaskRecoveryAction.REUSE_COMPLETED
    assert by_id["e4"].action is TaskRecoveryAction.REQUEST_USER


def test_compensation_transaction_executes_success_and_failure() -> None:
    class Runtime:
        def __init__(self) -> None:
            self.state = type("State", (), {
                "side_effects": (
                    _effect("ok", SideEffectStatus.COMMITTED),
                    _effect("bad", SideEffectStatus.COMMITTED),
                    _effect("manual", SideEffectStatus.COMMITTED, auto=False),
                    _effect("unknown", SideEffectStatus.UNKNOWN),
                )
            })()
            self.events = []
            self.updates = []

        def inspect(self, task_id):
            assert task_id == "task-1"
            return self.state

        def update_side_effect(self, task_id, effect_id, status, **kwargs):
            self.updates.append((effect_id, status, kwargs))

        def record_event(self, task_id, payload, *, event_type=""):
            self.events.append((task_id, event_type, payload))

    runtime = Runtime()
    calls: list[tuple[str, dict[str, object]]] = []

    async def execute(tool_name, arguments):
        calls.append((tool_name, dict(arguments)))
        if arguments.get("target") == "bad":
            raise RuntimeError("compensation failed")
        return True

    result = asyncio.run(run_compensation_transaction(
        runtime, "task-1", execute=execute))
    assert [name for name, _ in calls] == ["undo_step", "undo_step"]
    assert calls[0][1] == {"target": "bad"}
    assert calls[1][1] == {"target": "ok"}
    assert result.compensated == ("ok",)
    assert result.failed == ("bad",)
    assert result.skipped == ()
    assert set(result.requires_user) == {"manual", "unknown"}
    statuses = {item[0]: item[1] for item in runtime.updates}
    assert statuses["ok"] is SideEffectStatus.COMPENSATED
    assert statuses["bad"] is SideEffectStatus.COMPENSATION_FAILED
    assert runtime.events[-1][1] == "compensation_transaction"
