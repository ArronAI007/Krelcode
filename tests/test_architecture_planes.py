"""Three-plane contracts, resource refs and control ports."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.architecture import (
    ComponentRole,
    ControlDecisionValue,
    ExecutionLocation,
    ExecutionPlane,
    ExecutionTopology,
    ResourceKind,
    ResourceRef,
    RuntimeResponsibilityManifest,
)
from krelcode.contracts.capacity import CapacityDecision, CapacityReasonCode
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.state.storage.data_plane import LocalDataPlaneCatalog


def test_topology_and_responsibility_manifest_are_stable() -> None:
    topology = ExecutionTopology(
        harness_location=ExecutionLocation.IN_PROCESS,
        runtime_location=ExecutionLocation.DAEMON,
        sandbox_location=ExecutionLocation.SELF_HOSTED,
        state_backend="task-store",
        checkpoint_kinds=("context", "task_state"),
    )
    manifest = RuntimeResponsibilityManifest(
        harness_version="h1",
        runtime_version="r1",
        topology=topology,
    )

    assert topology.digest
    assert manifest.digest
    assert manifest.to_dict()["topology"]["sandbox_location"] == (
        "self_hosted"
    )


def test_capacity_decision_maps_to_unified_control_decision() -> None:
    decision = CapacityDecision(
        decision_id="cap-1",
        allowed=False,
        reason_code=CapacityReasonCode.ADMISSION_QUEUE_FULL,
        task_id="task-1",
        tenant_id="tenant-1",
        queue_position=3,
        retry_after_seconds=2,
        active=2,
        queued=3,
        ready=1,
        limiting_resource="task_queue",
    )
    control = decision.as_control_decision()

    assert control.plane is ExecutionPlane.CONTROL
    assert control.component is ComponentRole.AGENT_RUNTIME
    assert control.decision is ControlDecisionValue.DENY
    assert control.reason_code == "admission_queue_full"


def test_data_plane_catalog_keeps_stable_resource_refs(
    tmp_path: Path,
) -> None:
    path = tmp_path / "artifact.txt"
    path.write_text("artifact", encoding="utf-8")
    catalog = LocalDataPlaneCatalog(tmp_path / "resources.json")
    ref = catalog.put(ResourceRef(
        ref_id="",
        kind=ResourceKind.ARTIFACT,
        stable_id="artifact-1",
        task_id="task-1",
        uri=path.as_uri(),
        metadata={"local_path": str(path)},
    ))

    assert catalog.verify(ref.ref_id)
    assert catalog.retain(ref.ref_id, "project").retention == "project"
    assert catalog.list_for_task("task-1")[0].stable_id == "artifact-1"
    assert catalog.delete(ref.ref_id)
    assert catalog.get(ref.ref_id) is None


def test_task_trace_contains_plane_and_responsibility_context() -> None:
    class Executor(RuntimeTaskExecutorPort):
        async def execute(self, task: RuntimeTask) -> str:
            return task.message

    async def scenario() -> tuple[dict[str, object], ...]:
        runtime = LocalTaskRuntime()
        task = RuntimeTask(
            turn_id="plane",
            message="plane",
            application=ApplicationRequestFactory.from_input_source(
                "headless",
                goal="plane",
            ),
        )
        handle = runtime.submit(task, Executor())
        await handle.wait()
        return tuple(
            dict(item) for item in runtime.read_events(handle.task_id)
        )

    events = asyncio.run(scenario())

    assert events
    payloads = tuple(
        item["payload"]
        for item in events
        if isinstance(item.get("payload"), dict)
    )
    assert payloads[0]["plane"] == "execution"
    assert payloads[0]["component"] == "agent_runtime"
    assert any(
        item.get("responsibility_manifest_digest")
        for item in payloads
    )
