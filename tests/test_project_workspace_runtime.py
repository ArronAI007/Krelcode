"""Project workspace continuity and Environment snapshot restoration."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

from krelcode.agent.turn.runtime_environment_query import EnvironmentQueryMixin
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
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.runtime.environment.pool import EnvironmentPool
from krelcode.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.safety.sandbox import ExecutionSandbox
from krelcode.storage.project_workspace_store import LocalProjectWorkspaceStore
from krelcode.storage.artifact_store import LocalArtifactStore
from krelcode.contracts.workspace_runtime import WorkspaceLease


def _contract() -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="project-code",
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
            on_failure=CleanupMode.ON_TERMINAL,
        ),
        persistence=PersistencePolicy(
            snapshot_on_start=True,
            snapshot_on_complete=True,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
    )


def _sandbox(root: Path) -> ExecutionSandbox:
    return ExecutionSandbox(
        root,
        backend="static",
        resource_limits=SandboxResourceLimits(
            cpu_seconds=30,
            memory_mb=512,
            storage_mb=100,
            process_limit=32,
        ),
    )


def test_project_workspace_index_persists_lease_and_snapshot(
    tmp_path: Path,
) -> None:
    path = tmp_path / "workspaces.json"
    store = LocalProjectWorkspaceStore(path)
    workspace = store.get_or_create(
        "workspace-project-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )
    lease = WorkspaceLease(
        lease_id="wslease-1",
        workspace_id=workspace.workspace_id,
        task_id="task-1",
        environment_id="env-1",
    )
    active = store.record_lease(lease)
    completed = store.record_completion(
        workspace.workspace_id,
        environment_id="env-1",
        snapshot={
            "snapshot_id": "snap-1",
            "contract_digest": "digest-1",
            "path": "/snapshots/snap-1",
            "backend": "static",
        },
    )
    reloaded = LocalProjectWorkspaceStore(path)
    restored = reloaded.get(workspace.workspace_id)

    assert active.status.value == "active"
    assert completed.generation == 1
    assert restored is not None
    assert restored.latest_continuation is not None
    assert restored.latest_continuation.snapshot_id == "snap-1"
    assert restored.status.value == "idle"


def test_environment_pool_restores_project_snapshot(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "base.txt").write_text("base")
    provisioner = LocalEnvironmentProvisioner(
        source,
        sandbox=_sandbox(source),
        state_root=tmp_path / ".krelcode" / "environments",
    )
    lifecycle = EnvironmentLifecycleDriver(
        provisioner,
        artifact_store=LocalArtifactStore(
            tmp_path / ".krelcode" / "artifacts"),
        workspace_root=source,
    )
    pool = EnvironmentPool(
        provisioner,
        lifecycle,
        idle_ttl_seconds=1,
    )
    contract = _contract()

    async def scenario():
        first = await pool.acquire(
            contract,
            task_id="task-1",
            session_id="session-1",
            workspace_id="workspace-1",
        )
        root = Path(first.instance.workspace_root)
        (root / "base.txt").write_text("persisted")
        completion = await pool.release(
            first,
            success=True,
            keep_for_reuse=True,
        )
        await pool.reap_idle(now=10**12)
        second = await pool.acquire(
            contract,
            task_id="task-2",
            session_id="session-1",
            restore_snapshot=completion.snapshot_ref,
            workspace_id="workspace-1",
        )
        value = (Path(second.instance.workspace_root) / "base.txt").read_text()
        await pool.release(second, success=True)
        return value

    assert asyncio.run(scenario()) == "persisted"


def test_waiting_suspends_and_resumes_project_workspace(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    provisioner = LocalEnvironmentProvisioner(
        source,
        sandbox=_sandbox(source),
        state_root=tmp_path / ".krelcode" / "environments",
    )
    lifecycle = EnvironmentLifecycleDriver(
        provisioner,
        artifact_store=LocalArtifactStore(
            tmp_path / ".krelcode" / "artifacts"),
        workspace_root=source,
    )
    pool = EnvironmentPool(provisioner, lifecycle, idle_ttl_seconds=1)
    store = LocalProjectWorkspaceStore(tmp_path / "workspaces.json")
    store.get_or_create("workspace-wait")

    class Turn:
        environment = None

        def bind_environment(self, instance):
            self.environment = instance

    class Host(EnvironmentQueryMixin):
        environment_lifecycle = lifecycle
        environment_pool = pool
        workspace_store = store
        task_runtime = None
        sandbox_binding = None
        _session_id = "session-wait"
        _control_tasks = set()
        _environment_leases = {}
        _suspended_environments = {}
        _environment_suspend_lock = asyncio.Lock()
        _turn = Turn()
        last_close_errors = ()

    contract = _contract()

    async def scenario() -> str:
        host = Host()
        lease = await pool.acquire(
            contract,
            task_id="task-wait",
            session_id="session-wait",
            workspace_id="workspace-wait",
        )
        lease = replace(
            lease,
            metadata={"workspace_id": "workspace-wait"},
        )
        host._environment_leases["task-wait"] = lease
        store.record_lease(WorkspaceLease(
            lease_id="wslease-wait",
            workspace_id="workspace-wait",
            task_id="task-wait",
            environment_id=lease.instance.instance_id,
        ))
        root = Path(lease.instance.workspace_root)
        (root / "base.txt").write_text("waiting")
        await host._suspend_environment_for_waiting("task-wait")
        assert "task-wait" not in host._environment_leases
        await host._resume_environment_from_waiting("task-wait")
        resumed = host._environment_leases["task-wait"]
        value = (Path(resumed.instance.workspace_root) / "base.txt").read_text()
        await host._finish_environment_for_task("task-wait", True)
        await pool.close()
        return value

    assert asyncio.run(scenario()) == "waiting"
