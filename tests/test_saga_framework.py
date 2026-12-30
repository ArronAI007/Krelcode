"""Complete Saga framework: state machine, persistence, resume and compensation."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from krelcode.contracts.recovery import SagaStatus, SagaStepStatus
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.scheduling.runtime.execution import (
    SagaCoordinator,
    SagaStepHandler,
)
from krelcode.state.storage.recovery_bundle_store import (
    InMemorySagaStore,
    LocalSagaStore,
)


def test_saga_completes_persists_log_and_idempotency_keys(tmp_path) -> None:
    order: list[str] = []
    store = LocalSagaStore(tmp_path / "sagas")

    async def execute(name: str):
        order.append(name)
        return {"step": name}

    handlers = [
        SagaStepHandler(
            "reserve", "Reserve", execute=lambda n="reserve": execute(n)),
        SagaStepHandler(
            "charge", "Charge", execute=lambda n="charge": execute(n)),
        SagaStepHandler(
            "ship", "Ship", execute=lambda n="ship": execute(n)),
    ]
    coordinator = SagaCoordinator(store)
    saga = asyncio.run(coordinator.run(
        "order-1", handlers, task_id="task-1"))
    assert saga.status is SagaStatus.COMPLETED
    assert order == ["reserve", "charge", "ship"]
    assert [step.status for step in saga.steps] == [
        SagaStepStatus.COMPLETED] * 3
    assert [step.idempotency_key for step in saga.steps] == [
        "order-1:reserve:action",
        "order-1:charge:action",
        "order-1:ship:action",
    ]
    assert [entry.event_type for entry in saga.log] == [
        "saga_created",
        "saga_started",
        "step_started", "step_completed",
        "step_started", "step_completed",
        "step_started", "step_completed",
        "saga_completed",
    ]
    assert saga.log[2].sequence == 3

    restored = LocalSagaStore(tmp_path / "sagas").load("order-1")
    assert restored is not None
    assert restored.status is SagaStatus.COMPLETED
    assert restored.steps == saga.steps
    assert coordinator.get("order-1") is not None


def test_saga_failure_runs_reverse_compensation_with_retries() -> None:
    executed: list[str] = []
    compensated: list[str] = []
    attempts: dict[str, int] = {}

    async def step1():
        executed.append("s1")
        return True

    async def step2():
        executed.append("s2")
        return True

    async def step3():
        attempts["s3"] = attempts.get("s3", 0) + 1
        raise RuntimeError("downstream failed")

    async def undo2(step):
        attempts["undo2"] = attempts.get("undo2", 0) + 1
        if attempts["undo2"] == 1:
            raise RuntimeError("temporary undo error")
        compensated.append(step.step_id)

    async def undo1(step):
        compensated.append(step.step_id)

    handlers = [
        SagaStepHandler("s1", execute=step1, compensate=undo1),
        SagaStepHandler(
            "s2", execute=step2, compensate=undo2,
            compensation_max_attempts=2),
        SagaStepHandler(
            "s3", execute=step3, max_attempts=2),
    ]
    coordinator = SagaCoordinator(InMemorySagaStore())
    saga = asyncio.run(coordinator.run("saga-fail", handlers))
    assert executed == ["s1", "s2"]
    assert attempts["s3"] == 2
    assert attempts["undo2"] == 2
    assert compensated == ["s2", "s1"]
    assert saga.status is SagaStatus.COMPENSATED
    assert saga.step("s1").status is SagaStepStatus.COMPENSATED
    assert saga.step("s2").status is SagaStepStatus.COMPENSATED
    assert saga.step("s3").status is SagaStepStatus.FAILED
    events = [entry.event_type for entry in saga.log]
    assert "step_retry_scheduled" in events
    assert "compensation_retry_scheduled" in events
    assert "step_failed" in events
    assert "compensation_completed" in events
    assert events[-1] == "saga_compensated"


def test_saga_compensation_failure_is_explicit_and_fail_closed() -> None:
    async def execute():
        return True

    async def failing_undo(step):
        raise RuntimeError("cannot undo")

    handlers = [
        SagaStepHandler("s1", execute=execute, compensate=failing_undo),
        SagaStepHandler(
            "s2",
            execute=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        ),
    ]
    coordinator = SagaCoordinator(InMemorySagaStore())
    saga = asyncio.run(coordinator.run("saga-comp-fail", handlers))
    assert saga.status is SagaStatus.COMPENSATION_FAILED
    assert saga.step("s1").status is SagaStepStatus.COMPENSATION_FAILED
    assert "cannot undo" in saga.step("s1").error
    assert saga.log[-1].event_type == "saga_compensation_failed"


def test_saga_resume_skips_completed_steps_after_crash() -> None:
    executed: list[str] = []

    class CrashStore(InMemorySagaStore):
        def __init__(self, crash_at: int) -> None:
            super().__init__()
            self.crash_at = crash_at
            self.saves = 0

        def save(self, saga):
            self.saves += 1
            result = super().save(saga)
            if self.saves == self.crash_at:
                raise RuntimeError("simulated crash after checkpoint")
            return result

    # crash right after the step_completed checkpoint for s1 is persisted
    store = CrashStore(crash_at=7)
    handlers = [
        SagaStepHandler("s1", execute=lambda: _record(executed, "s1")),
        SagaStepHandler("s2", execute=lambda: _record(executed, "s2")),
    ]
    coordinator = SagaCoordinator(store)
    try:
        asyncio.run(coordinator.run("saga-crash", handlers))
    except RuntimeError as exc:
        assert "simulated crash" in str(exc)
    else:
        raise AssertionError("expected simulated crash")
    saved = store.load("saga-crash")
    assert saved is not None
    assert saved.step("s1").status is SagaStepStatus.COMPLETED
    assert saved.step("s2").status is SagaStepStatus.PENDING

    resumed = asyncio.run(coordinator.run("saga-crash", handlers))
    assert resumed.status is SagaStatus.COMPLETED
    assert executed == ["s1", "s2"]
    assert "saga_resumed" in [entry.event_type for entry in resumed.log]


async def _record(target: list[str], value: str) -> str:
    target.append(value)
    return value


def test_saga_cancel_compensates_completed_or_cancels_empty() -> None:
    compensated: list[str] = []

    async def undo(step):
        compensated.append(step.step_id)

    handlers = [
        SagaStepHandler("s1", execute=lambda: _async("ok"),
                        compensate=undo),
        SagaStepHandler("s2", execute=lambda: _async("ok"),
                        compensate=undo),
    ]
    store = InMemorySagaStore()
    coordinator = SagaCoordinator(store)
    empty = asyncio.run(coordinator.run("empty", handlers[:1]))
    assert empty.status is SagaStatus.COMPLETED
    # New saga with only a pending step: cancel before running it.
    from krelcode.contracts.recovery_actions import new_saga
    store.save(new_saga("pending", [
        {"step_id": "a", "max_attempts": 1},
    ]))
    cancelled = asyncio.run(coordinator.cancel("pending", handlers))
    assert cancelled.status is SagaStatus.CANCELLED

    store.save(new_saga("with-completed", [
        {"step_id": "s1", "max_attempts": 1},
        {"step_id": "s2", "max_attempts": 1},
    ]))
    # Mark s1 completed via forward run using only a handler for s1? Instead
    # run a saga that fails? Keep simple: manually mark one completed via
    # update helper then cancel.
    from krelcode.contracts.recovery_actions import update_saga_step
    saga = store.load("with-completed")
    saga = update_saga_step(saga, "s1", status="completed")
    store.save(saga)
    cancelled = asyncio.run(coordinator.cancel("with-completed", handlers))
    assert cancelled.status is SagaStatus.COMPENSATED
    assert compensated == ["s1"]


async def _async(value: str) -> str:
    return value


def test_builtin_file_compensation_captures_pre_image_and_restores(tmp_path) -> None:
    from types import SimpleNamespace

    from krelcode.contracts.tool import ToolContext
    from krelcode.core.messages import ToolCall
    from krelcode.decision.agent.turn.tool.tool_execution_run import (
        capture_compensation_payload,
        execute_compensation_tool,
    )
    from krelcode.execution.tools.builtin.edit_file import EditFileTool
    from krelcode.execution.tools.builtin.write_file import WriteFileTool

    assert WriteFileTool.side_effect_contract.auto_compensate is True
    assert WriteFileTool.side_effect_contract.compensation_tool == "restore_file"
    assert EditFileTool.side_effect_contract.auto_compensate is True
    assert EditFileTool.side_effect_contract.compensation_tool == "restore_file"

    target = tmp_path / "note.txt"
    target.write_text("original\n", encoding="utf-8")
    loop = SimpleNamespace(
        _turn_tool_context=ToolContext(workspace_root=tmp_path))
    call = ToolCall(id="c1", name="edit_file", arguments={
        "path": "note.txt",
        "old_string": "original",
        "new_string": "changed",
    })
    payload = capture_compensation_payload(
        loop, EditFileTool.side_effect_contract, call)
    assert payload["existed"] is True
    assert payload["content"] == "original\n"

    target.write_text("changed\n", encoding="utf-8")
    result = asyncio.run(execute_compensation_tool(
        loop, "restore_file",
        {"path": "note.txt", "pre_image": dict(payload)},
    ))
    assert result.is_error is False
    assert target.read_text(encoding="utf-8") == "original\n"

    created_call = ToolCall(id="c2", name="write_file", arguments={
        "path": "new.txt",
        "content": "hello",
    })
    created_payload = capture_compensation_payload(
        loop, WriteFileTool.side_effect_contract, created_call)
    assert created_payload == {"path": "new.txt", "existed": False}
    (tmp_path / "new.txt").write_text("hello", encoding="utf-8")
    result = asyncio.run(execute_compensation_tool(
        loop, "restore_file",
        {"path": "new.txt", "pre_image": dict(created_payload)},
    ))
    assert result.is_error is False
    assert not (tmp_path / "new.txt").exists()


def test_terminal_failure_event_runs_automatic_compensation_and_logs_saga(tmp_path) -> None:
    from types import SimpleNamespace

    from krelcode.contracts.side_effects import TaskSideEffectRecord
    from krelcode.contracts.tool import ToolContext
    from krelcode.core.events import RunFailed
    from krelcode.decision.agent.turn.tool.side_effect_runtime import (
        record_side_effect_event,
    )

    class FakeTaskRuntime:
        def __init__(self, record: TaskSideEffectRecord) -> None:
            self.state = SimpleNamespace(side_effects=(record,))
            self.events: list[tuple[str, str, object]] = []

        def inspect(self, task_id: str):
            assert task_id == "task-1"
            return self.state

        def update_side_effect(
            self, task_id: str, effect_id: str, status, **kwargs
        ) -> None:
            assert task_id == "task-1"
            updated = []
            for item in self.state.side_effects:
                if item.effect_id == effect_id:
                    updated.append(replace(
                        item,
                        status=status,
                        evidence={**dict(item.evidence), **dict(kwargs)}))
                else:
                    updated.append(item)
            self.state = SimpleNamespace(side_effects=tuple(updated))

        def record_event(self, task_id: str, payload, *, event_type: str = ""):
            self.events.append((task_id, event_type, payload))

    target = tmp_path / "auto.txt"
    target.write_text("after", encoding="utf-8")
    effect = TaskSideEffectRecord(
        effect_id="effect-1",
        task_id="task-1",
        kind="file_mutation",
        resource="auto.txt",
        status="committed",
        metadata={
            "auto_compensate": True,
            "compensation_tool": "restore_file",
            "compensation_arguments": {"path": "auto.txt"},
            "compensation_payload": {
                "path": "auto.txt",
                "existed": True,
                "content": "before",
            },
        },
    )
    saga_store = InMemorySagaStore()
    runtime = SimpleNamespace(
        task_runtime=FakeTaskRuntime(effect),
        _query=SimpleNamespace(task_id="task-1"),
        saga_store=saga_store,
    )
    loop = SimpleNamespace(
        _turn_tool_context=ToolContext(workspace_root=tmp_path))

    asyncio.run(record_side_effect_event(
        runtime, RunFailed(reason="boom", turn_id="turn-1"), loop))

    assert target.read_text(encoding="utf-8") == "before"
    status = runtime.task_runtime.state.side_effects[0].status
    assert status is SideEffectStatus.COMPENSATED
    assert any(
        event_type == "compensation_transaction"
        for _, event_type, _ in runtime.task_runtime.events
    )
    saga = saga_store.load("task-compensation-task-1")
    assert saga is not None
    assert saga.status is SagaStatus.COMPENSATED
    assert saga.log

    # A later cancellation with another committed effect also auto-compensates
    # and extends the existing durable Saga projection.
    target2 = tmp_path / "cancel.txt"
    target2.write_text("after", encoding="utf-8")
    second = TaskSideEffectRecord(
        effect_id="effect-2",
        task_id="task-1",
        kind="file_mutation",
        resource="cancel.txt",
        status="committed",
        metadata={
            "auto_compensate": True,
            "compensation_tool": "restore_file",
            "compensation_arguments": {"path": "cancel.txt"},
            "compensation_payload": {
                "path": "cancel.txt",
                "existed": True,
                "content": "before",
            },
        },
    )
    runtime.task_runtime.state = SimpleNamespace(
        side_effects=(*runtime.task_runtime.state.side_effects, second))
    from krelcode.core.events import RunCancelled
    asyncio.run(record_side_effect_event(
        runtime, RunCancelled(reason="cancelled", turn_id="turn-1"), loop))
    assert target2.read_text(encoding="utf-8") == "before"
    extended = saga_store.load("task-compensation-task-1")
    assert extended is not None
    assert extended.step("effect-2") is not None
    assert extended.status is SagaStatus.COMPENSATED
