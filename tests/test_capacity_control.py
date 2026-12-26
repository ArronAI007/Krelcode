"""Task readiness timelines, capacity admission and prewarm pools."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.capacity import (
    CapacityReasonCode,
    PrewarmPoolSpec,
    TaskReadyStage,
)
from krelcode.contracts.environment_models import (
    CleanupMode,
    CleanupPolicy,
    EnvironmentContract,
    EnvironmentKind,
    EnvironmentResourceLimits,
    EnvironmentWorkspacePolicy,
    NetworkMode,
    NetworkPolicy,
    PersistencePolicy,
)
from krelcode.contracts.environment_reuse import EnvironmentReuseTicket
from krelcode.contracts.environment_template import EnvironmentTemplateManifest
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.scheduling.runtime.capacity import CapacityLimits, LocalCapacityController
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.pool import EnvironmentPool
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.contracts.task_errors import RuntimeCapacityExceeded
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.storage.project_workspace_store import LocalProjectWorkspaceStore
from krelcode.state.storage.artifact_store import LocalArtifactStore


def _task(turn_id: str) -> RuntimeTask:
    return RuntimeTask(
        turn_id=turn_id,
        message="ready",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="ready",
        ),
    )


def test_capacity_rejection_is_structured_and_drain_blocks_admission() -> None:
    class SlowExecutor(RuntimeTaskExecutorPort):
        async def execute(self, task: RuntimeTask) -> str:
            await asyncio.sleep(10)
            return task.message

    async def scenario() -> None:
        controller = LocalCapacityController(CapacityLimits(
            max_active_tasks=1,
            max_queued_tasks=0,
        ))
        runtime = LocalTaskRuntime(
            max_concurrency=1,
            max_queue_size=0,
            capacity_controller=controller,
        )
        first = runtime.submit(_task("one"), SlowExecutor())
        with pytest.raises(RuntimeCapacityExceeded) as captured:
            runtime.submit(_task("two"), SlowExecutor())
        assert (
            captured.value.decision.reason_code
            is CapacityReasonCode.ADMISSION_QUEUE_FULL
        )
        assert captured.value.decision.retry_after_seconds >= 0
        await runtime.cancel(first.task_id)
        runtime.begin_drain()
        with pytest.raises(RuntimeCapacityExceeded) as draining:
            runtime.submit(_task("three"), SlowExecutor())
        assert draining.value.decision.reason_code is CapacityReasonCode.DRAINING
        snapshot = runtime.capacity_snapshot()
        assert snapshot.metrics["queue_rejection_rate"] > 0
        assert snapshot.drain_state == "draining"

    asyncio.run(scenario())


def test_task_ready_timeline_projects_ttfu_and_queue_metrics() -> None:
    class Executor(RuntimeTaskExecutorPort):
        async def execute(self, task: RuntimeTask) -> str:
            return task.message

    async def scenario() -> None:
        runtime = LocalTaskRuntime()
        handle = runtime.submit(_task("timeline"), Executor())
        runtime.record_ready_stage(
            handle.task_id, TaskReadyStage.ENVIRONMENT_REQUESTED)
        runtime.record_ready_stage(
            handle.task_id, TaskReadyStage.COLD_START_COMPLETED)
        runtime.record_ready_stage(
            handle.task_id, TaskReadyStage.FIRST_TOOL_EXECUTABLE)
        timeline = runtime.task_ready_timeline(handle.task_id)
        assert timeline is not None
        assert TaskReadyStage.ENVIRONMENT_REQUESTED.value in timeline.stages
        assert timeline.ttfu_ms >= 0
        snapshot = runtime.capacity_snapshot()
        assert snapshot.resources
        await handle.wait()

    asyncio.run(scenario())


def test_adaptive_prewarm_target_is_bounded() -> None:
    spec = PrewarmPoolSpec(
        template_id="coding",
        version="1",
        digest="digest",
        contract_digest="contract",
        min_ready=1,
        max_ready=3,
        target_utilization=0.7,
    )

    assert spec.target_ready(
        queue_depth=20,
        p95_wait_ms=10_000,
        warm_hit_rate=0.1,
        creation_failure_rate=0.0,
    ) == 3
    assert spec.target_ready(
        queue_depth=0,
        p95_wait_ms=0,
        warm_hit_rate=1.0,
        creation_failure_rate=0.9,
        storage_pressure=0.95,
    ) == 1


def _contract() -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="prewarm",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        network=NetworkPolicy(
            mode=NetworkMode.DENY,
            require_enforcement=False,
        ),
        resources=EnvironmentResourceLimits(
            cpu_seconds=30,
            memory_mb=512,
            storage_mb=100,
            process_limit=32,
        ),
        cleanup=CleanupPolicy(
            on_success=CleanupMode.KEEP,
            on_failure=CleanupMode.KEEP,
        ),
        persistence=PersistencePolicy(
            snapshot_on_start=False,
            snapshot_on_complete=False,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
    )


def test_prewarm_pool_replenishes_and_serves_unbound_environment(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "base.txt").write_text("base")
    provisioner = LocalEnvironmentProvisioner(
        source,
        sandbox=ExecutionSandbox(
            source,
            backend="static",
            resource_limits=SandboxResourceLimits(
                cpu_seconds=30,
                memory_mb=512,
                storage_mb=100,
                process_limit=32,
            ),
        ),
        state_root=tmp_path / ".krelcode" / "environments",
    )
    lifecycle = EnvironmentLifecycleDriver(
        provisioner,
        artifact_store=LocalArtifactStore(tmp_path / "artifacts"),
        strict_contract=False,
        workspace_root=source,
    )
    pool = EnvironmentPool(provisioner, lifecycle)
    contract = _contract()
    template = EnvironmentTemplateManifest(
        template_id="coding",
        version="1.0.0",
        contract=contract,
        readiness_probe_version="probe-1",
        test_cases=("smoke",),
        conformance={"passed": True},
        metadata={"contract_digest": contract.digest},
    ).publish()
    spec = PrewarmPoolSpec(
        template_id=template.template_id,
        version=template.version,
        digest=template.digest,
        contract_digest=contract.digest,
        min_ready=1,
        max_ready=1,
    )
    pool.configure_prewarm(template, spec)

    async def scenario() -> tuple[str, bool, dict[str, object]]:
        created = await pool.replenish_prewarm()
        assert len(created) == 1
        prewarm_instance = provisioner.inspect(created[0])
        assert not prewarm_instance.metadata.get("tenant_id")
        assert not prewarm_instance.metadata.get("workspace_id")
        assert not prewarm_instance.metadata.get("capability_grant")
        assert not prewarm_instance.metadata.get("egress_proxy_grant")
        workspace_store = LocalProjectWorkspaceStore(
            tmp_path / "workspaces.json")
        workspace_store.get_or_create(
            "workspace-prewarm",
            principal_id="principal-1",
            tenant_id="tenant-1",
            project_id="project-1",
        )
        pool.workspace_store = workspace_store
        pool.require_workspace_ownership = True
        lease = await pool.acquire_template(
            template,
            EnvironmentReuseTicket(
                ticket_id="",
                template_id=template.template_id,
                template_version=template.version,
                template_digest=template.digest,
                contract_digest=contract.digest,
                workspace_id="workspace-prewarm",
                task_id="task-prewarm",
                tenant_id="tenant-1",
                principal_id="principal-1",
                project_id="project-1",
                readiness_probe_version="probe-1",
                expires_at=10**12,
            ),
            load_profile="tool_execution",
        )
        counts = pool.capacity_counts()
        await pool.release(lease, success=True)
        return (
            lease.instance.instance_id,
            bool(lease.metadata.get("prewarmed")),
            counts,
        )

    environment_id, prewarmed, counts = asyncio.run(scenario())

    assert environment_id
    assert prewarmed is True
    assert counts["warm"] == 0
    assert pool.metrics_snapshot().prewarm_hits == 1
