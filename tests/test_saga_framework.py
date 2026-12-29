"""Complete Saga framework: state machine, persistence, resume and compensation."""

from __future__ import annotations

import asyncio

from krelcode.contracts.recovery import SagaStatus, SagaStepStatus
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
