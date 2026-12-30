"""Compensation contract registration, idempotency, reverse order and HITL."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

from krelcode.contracts.side_effects import SideEffectStatus, TaskSideEffectRecord
from krelcode.contracts.tool import (
    SideEffectKind,
    ToolSideEffectContract,
    ToolResult,
)
from krelcode.core.events import RunFailed, SideEffectConfirmationRequired
from krelcode.decision.agent.turn.tool.side_effect_runtime import (
    record_side_effect_event,
)
from krelcode.decision.agent.turn.tool.tool_execution_run import (
    run_compensation_transaction,
)
from krelcode.execution.tools.builtin.edit_file import EditFileTool
from krelcode.execution.tools.builtin.job_tools import JobKillTool
from krelcode.execution.tools.builtin.write_file import WriteFileTool
from krelcode.execution.tools.registry import ToolRegistry


def _tool(name: str, contract: ToolSideEffectContract | None):
    class Demo:
        description = "demo"
        parameters = {"type": "object", "properties": {}}
        read_only = False

        async def execute(self, args, ctx):
            del args, ctx
            return ToolResult(content="ok")

    tool = Demo()
    tool.name = name
    if contract is not None:
        tool.side_effect_contract = contract
    return tool


def test_registration_requires_compensation_function_and_idempotency() -> None:
    missing_tool = _tool("mutating", ToolSideEffectContract(
        kind=SideEffectKind.FILE_MUTATION))
    try:
        ToolRegistry().register(missing_tool)
    except ValueError as exc:
        assert "compensation_tool" in str(exc)
    else:
        raise AssertionError("缺少补偿函数必须被拒绝注册")

    non_idempotent = _tool("mutating2", ToolSideEffectContract(
        kind=SideEffectKind.FILE_MUTATION,
        compensation_tool="restore_file",
        compensation_idempotent=False,
    ))
    try:
        ToolRegistry().register(non_idempotent)
    except ValueError as exc:
        assert "compensation_idempotent" in str(exc)
    else:
        raise AssertionError("非幂等补偿函数必须被拒绝注册")

    valid = _tool("mutating3", ToolSideEffectContract(
        kind=SideEffectKind.FILE_MUTATION,
        compensation_tool="restore_file",
        compensation_idempotent=True,
    ))
    registry = ToolRegistry()
    registry.register(valid)
    assert registry.descriptor("mutating3") is not None

    # Undeclared non-readonly tools receive the fail-closed idempotent fallback.
    implicit = ToolRegistry()
    implicit.register(_tool("implicit_mutator", None))
    contract = implicit.descriptor("implicit_mutator").side_effect  # type: ignore[union-attr]
    assert contract.kind is not SideEffectKind.NONE
    assert contract.compensation_tool == "request_human_compensation"
    assert contract.compensation_idempotent is True

    for tool in (WriteFileTool(), EditFileTool(), JobKillTool()):
        descriptor = ToolRegistry()
        descriptor.register(tool)
        side_effect = descriptor.descriptor(tool.name).side_effect  # type: ignore[union-attr]
        assert side_effect.compensation_tool
        assert side_effect.compensation_idempotent is True


def test_compensation_chain_is_reverse_and_idempotent_on_replay() -> None:
    class Runtime:
        def __init__(self) -> None:
            self.state = SimpleNamespace(side_effects=(
                self._effect("first"),
                self._effect("second"),
                self._effect("third"),
            ))
            self.events: list[tuple[str, str, object]] = []

        @staticmethod
        def _effect(effect_id: str) -> TaskSideEffectRecord:
            return TaskSideEffectRecord(
                effect_id=effect_id,
                task_id="task-1",
                kind="file_mutation",
                resource=effect_id,
                status=SideEffectStatus.COMMITTED,
                metadata={
                    "auto_compensate": True,
                    "compensation_tool": "undo_tool",
                    "compensation_arguments": {"target": effect_id},
                },
            )

        def inspect(self, task_id: str):
            assert task_id == "task-1"
            return self.state

        def update_side_effect(
            self, task_id: str, effect_id: str, status, **kwargs
        ) -> None:
            assert task_id == "task-1"
            effects = []
            for item in self.state.side_effects:
                if item.effect_id == effect_id:
                    effects.append(replace(item, status=status))
                else:
                    effects.append(item)
            self.state = SimpleNamespace(side_effects=tuple(effects))

        def record_event(self, task_id: str, payload, *, event_type: str = "") -> None:
            self.events.append((task_id, event_type, payload))

    calls: list[str] = []

    async def execute(tool_name: str, arguments) -> bool:
        calls.append(str(arguments.get("target") or ""))
        return True

    runtime = Runtime()
    first = asyncio.run(run_compensation_transaction(
        runtime, "task-1", execute=execute))
    assert calls == ["third", "second", "first"]
    assert first.compensated == ("third", "second", "first")
    assert first.human_intervention_required is False

    # Replaying the same compensation chain is a no-op: compensated effects
    # are skipped and the compensation executor is not called again.
    second = asyncio.run(run_compensation_transaction(
        runtime, "task-1", execute=execute))
    assert calls == ["third", "second", "first"]
    assert second.attempted == ()
    assert second.human_intervention_required is False


def test_compensation_failure_requires_human_intervention() -> None:
    class Runtime:
        def __init__(self) -> None:
            self.state = SimpleNamespace(side_effects=(TaskSideEffectRecord(
                effect_id="effect-1",
                task_id="task-1",
                kind="file_mutation",
                resource="a.txt",
                status=SideEffectStatus.COMMITTED,
                metadata={
                    "auto_compensate": True,
                    "compensation_tool": "undo_tool",
                    "compensation_arguments": {"target": "effect-1"},
                },
            ),))
            self.events: list[tuple[str, str, object]] = []
            self.updates: list[tuple[str, object, dict[str, object]]] = []

        def inspect(self, task_id: str):
            assert task_id == "task-1"
            return self.state

        def update_side_effect(self, task_id, effect_id, status, **kwargs):
            self.updates.append((effect_id, status, dict(kwargs)))
            self.state = SimpleNamespace(side_effects=(
                replace(self.state.side_effects[0], status=status),))

        def record_event(self, task_id, payload, *, event_type=""):
            self.events.append((task_id, event_type, payload))

    async def broken_execute(tool_name: str, arguments) -> bool:
        raise RuntimeError("undo unavailable")

    runtime = Runtime()
    result = asyncio.run(run_compensation_transaction(
        runtime, "task-1", execute=broken_execute))
    assert result.failed == ("effect-1",)
    assert result.human_intervention_required is True
    effect_id, status, kwargs = runtime.updates[0]
    assert effect_id == "effect-1"
    assert status is SideEffectStatus.COMPENSATION_FAILED
    evidence = kwargs["evidence"]
    assert evidence["requires_human"] is True
    assert evidence["human_intervention_required"] is True
    assert evidence["compensation_idempotency_key"].endswith("effect-1")
    event_types = [item[1] for item in runtime.events]
    assert "compensation_human_intervention_required" in event_types
    assert event_types[-1] == "compensation_transaction"


def test_auto_compensation_failure_emits_human_confirmation() -> None:
    class Runtime:
        def __init__(self) -> None:
            self.state = SimpleNamespace(side_effects=(TaskSideEffectRecord(
                effect_id="effect-manual",
                task_id="task-1",
                kind="external_state",
                resource="remote",
                status=SideEffectStatus.COMMITTED,
                metadata={
                    "auto_compensate": True,
                    "compensation_tool": "request_human_compensation",
                    "compensation_arguments": {"reason": "cannot undo"},
                },
            ),))
            self.events: list[tuple[str, str, object]] = []

        def inspect(self, task_id: str):
            assert task_id == "task-1"
            return self.state

        def update_side_effect(self, task_id, effect_id, status, **kwargs):
            self.state = SimpleNamespace(side_effects=(
                replace(self.state.side_effects[0], status=status),))

        def record_event(self, task_id, payload, *, event_type=""):
            self.events.append((task_id, event_type, payload))

    emitted: list[object] = []

    async def emit(event):
        emitted.append(event)

    runtime = SimpleNamespace(
        task_runtime=Runtime(),
        _query=SimpleNamespace(task_id="task-1"),
        saga_store=None,
    )
    loop = SimpleNamespace(
        _turn_tool_context=None,
        _emit=emit,
    )
    asyncio.run(record_side_effect_event(
        runtime, RunFailed(reason="boom", turn_id="turn-1"), loop))
    assert runtime.task_runtime.state.side_effects[0].status is (
        SideEffectStatus.COMPENSATION_FAILED)
    human_events = [
        event for event in emitted
        if isinstance(event, SideEffectConfirmationRequired)
    ]
    assert human_events
    assert human_events[0].status == "compensation_failed"
    assert human_events[0].evidence["requires_human"] is True
    assert any(
        event_type == "compensation_human_intervention_required"
        for _, event_type, _ in runtime.task_runtime.events
    )
