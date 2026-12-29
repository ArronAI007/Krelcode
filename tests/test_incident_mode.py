"""L5 global incident mode: admission gate and transition safety."""

from __future__ import annotations

import asyncio

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.capacity import CapacityReasonCode
from krelcode.contracts.recovery import (
    IncidentTransitionError,
    SystemIncidentMode,
    incident_transition_allowed,
    system_incident_snapshot,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.task_errors import RuntimeCapacityExceeded
from krelcode.scheduling.runtime.capacity import LocalCapacityController
from krelcode.scheduling.runtime.execution import LocalTaskRuntime


class _Executor:
    async def execute(self, task: RuntimeTask) -> str:
        return task.message


def _task(turn_id: str) -> RuntimeTask:
    return RuntimeTask(
        turn_id=turn_id,
        message="ready",
        application=ApplicationRequestFactory.from_input_source(
            "headless", goal="ready"),
    )


def test_incident_policy_and_transition_matrix() -> None:
    normal = system_incident_snapshot(SystemIncidentMode.NORMAL)
    assert normal.allow_new_admissions is True
    assert normal.suppress_auto_retry is False
    manual = system_incident_snapshot(SystemIncidentMode.MANUAL, "operator")
    assert manual.allow_new_admissions is False
    assert manual.suppress_auto_retry is True
    fail_closed = system_incident_snapshot(SystemIncidentMode.FAIL_CLOSED)
    assert fail_closed.allow_new_admissions is False
    assert incident_transition_allowed(
        SystemIncidentMode.DRAINING, SystemIncidentMode.RECOVERING)
    assert not incident_transition_allowed(
        SystemIncidentMode.MANUAL, SystemIncidentMode.NORMAL)
    assert not incident_transition_allowed(
        SystemIncidentMode.FAIL_CLOSED, SystemIncidentMode.NORMAL)


def test_capacity_controller_incident_gate_and_recovery_order() -> None:
    controller = LocalCapacityController()
    controller.transition_incident(
        SystemIncidentMode.DRAINING, reason="drain before upgrade")
    denied = controller.admit(
        task_id="t1", active=0, queued=0, ready=0)
    assert denied.allowed is False
    assert denied.reason_code is CapacityReasonCode.DRAINING
    with pytest.raises(IncidentTransitionError):
        controller.transition_incident(SystemIncidentMode.NORMAL)
    controller.transition_incident(
        SystemIncidentMode.RECOVERING, reason="restoring state")
    denied_recovering = controller.admit(
        task_id="t2", active=0, queued=0, ready=0)
    assert denied_recovering.allowed is False
    assert denied_recovering.reason_code is CapacityReasonCode.CLOSED
    controller.transition_incident(SystemIncidentMode.NORMAL, reason="healthy")
    allowed = controller.admit(
        task_id="t3", active=0, queued=0, ready=0)
    assert allowed.allowed is True
    snapshot = controller.snapshot(
        task_active=0, task_queued=0, environment_ready=0)
    assert snapshot.incident_mode == "normal"


def test_runtime_rejects_submission_in_manual_mode_and_recovers() -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime()
        runtime.transition_incident(
            SystemIncidentMode.MANUAL, reason="operator required")
        with pytest.raises(RuntimeCapacityExceeded) as captured:
            runtime.submit(_task("blocked"), _Executor())
        assert captured.value.decision.reason_code is CapacityReasonCode.CLOSED
        assert runtime.incident_snapshot().suppress_auto_retry is True
        runtime.transition_incident(SystemIncidentMode.RECOVERING)
        runtime.transition_incident(SystemIncidentMode.NORMAL)
        handle = runtime.submit(_task("ok"), _Executor())
        assert await handle.wait() == "ready"
        snapshot = runtime.capacity_snapshot()
        assert snapshot.incident_mode == "normal"

    asyncio.run(scenario())
