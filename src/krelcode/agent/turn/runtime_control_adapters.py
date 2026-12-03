"""Narrow control ports exposed by the in-process runtime facade."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence, cast

from ...contracts.capacity import CapacitySnapshot
from krelcode.contracts.runtime import RuntimeTaskState
from ...contracts.waiting import WakeEvent


class HarnessControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def steer(self, message: str) -> str:
        steer = getattr(self.host, "steer")
        return str(steer(message))

    async def interrupt(self, reason: str = "") -> bool:
        query = getattr(self.host, "_query", None)
        task_id = str(getattr(query, "task_id", "") or "")
        if not task_id:
            return False
        interrupt = getattr(self.host, "interrupt_current_action")
        return bool(await interrupt(reason, task_id=task_id))


class TaskRuntimeControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def inspect(self, task_id: str) -> RuntimeTaskState | None:
        inspect = getattr(self.host, "inspect_task", None)
        return inspect(task_id) if callable(inspect) else None

    async def cancel(self, task_id: str) -> bool:
        cancel = getattr(self.host, "cancel_task")
        return bool(await cancel(task_id))


class EnvironmentControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def active_environment_id(self, task_id: str) -> str:
        lease = getattr(self.host, "_environment_leases", {}).get(task_id)
        if lease is None:
            return ""
        return str(getattr(lease.instance, "instance_id", "") or "")


class CapacityControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def snapshot(self) -> CapacitySnapshot:
        snapshot = getattr(self.host, "capacity_snapshot")
        return cast(CapacitySnapshot, snapshot())


class WaitControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    async def submit_wake(
        self,
        *,
        task_id: str,
        source: str = "external_message",
        wait_id: str = "",
        resume_token: str = "",
        event_type: str = "",
        payload: Mapping[str, object] | None = None,
    ) -> WakeEvent:
        submit = getattr(self.host, "submit_wait_wake")
        return cast(WakeEvent, await submit(
            task_id=task_id,
            source=source,
            wait_id=wait_id,
            resume_token=resume_token,
            event_type=event_type,
            payload=payload,
        ))


class DrainControlAdapter:
    def __init__(self, host: object) -> None:
        self.host = host

    def begin(self) -> None:
        begin = getattr(self.host, "begin_drain")
        begin()

    async def drain(self, timeout_seconds: float = 30.0) -> Sequence[str]:
        drain = getattr(self.host, "drain")
        return tuple(await drain(timeout_seconds))


@dataclass(frozen=True)
class RuntimeControlPorts:
    harness: HarnessControlAdapter
    task: TaskRuntimeControlAdapter
    environment: EnvironmentControlAdapter
    capacity: CapacityControlAdapter
    wait: WaitControlAdapter
    drain: DrainControlAdapter


def build_runtime_control_ports(host: object) -> RuntimeControlPorts:
    return RuntimeControlPorts(
        harness=HarnessControlAdapter(host),
        task=TaskRuntimeControlAdapter(host),
        environment=EnvironmentControlAdapter(host),
        capacity=CapacityControlAdapter(host),
        wait=WaitControlAdapter(host),
        drain=DrainControlAdapter(host),
    )


__all__ = [
    "CapacityControlAdapter",
    "DrainControlAdapter",
    "EnvironmentControlAdapter",
    "HarnessControlAdapter",
    "RuntimeControlPorts",
    "TaskRuntimeControlAdapter",
    "WaitControlAdapter",
    "build_runtime_control_ports",
]
