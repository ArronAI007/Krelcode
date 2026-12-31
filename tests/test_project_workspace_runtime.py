"""Project workspace continuity and Environment snapshot restoration."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from krelcode.decision.agent.turn.assemble.runtime_environment_query import EnvironmentQueryMixin
from krelcode.decision.agent.turn.assemble.runtime_environment_finish import EnvironmentFinishMixin
from krelcode.decision.agent.turn.assemble.runtime_environment_start import EnvironmentStartMixin
from krelcode.decision.agent.turn.assemble.runtime_environment_support import _restore_expectation
from krelcode.contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentInstance,
    EnvironmentState,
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
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.scheduling.runtime.environment.pool import EnvironmentPool
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.mounts import WorkspaceMountError, apply_workspace_mounts
from krelcode.state.storage.workspace_retention import WorkspaceRetentionPolicy, WorkspaceRetentionReaper
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.storage.project_workspace_store import LocalPartitionedProjectWorkspaceStore, LocalProjectWorkspaceStore
from krelcode.contracts.workspace_runtime import (
    WorkspaceLeaseAcquireMode,
    WorkspaceLeaseConflict,
)
from krelcode.state.storage.session_affinity_store import LocalSessionAffinityStore
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.contracts.waiting import WaitExecutionPolicy
from krelcode.contracts.workspace_lifecycle import (
    ProjectWorkspace,
    SessionAffinity,
    WorkspaceContinuation,
    WorkspaceLease,
)
from krelcode.contracts.workspace_ports import workspace_id_for_scope
from krelcode.contracts.workspace_runtime import (
    WorkspaceMountMode,
    WorkspaceMountPolicy,
    WorkspaceMountStrategy,
)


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
        affinity_store = None
        workspace_mount_port = None
        task_runtime = None
        sandbox_binding = None
        _session_id = "session-wait"
        _control_tasks = set()
        _environment_leases = {}
        _suspended_environments = {}
        _environment_suspend_lock = asyncio.Lock()
        _turn = Turn()
        last_close_errors = ()
        suspend_checker = None
        last_suspend_decision = None
        wait_policy = WaitExecutionPolicy()
        wait_resume_verifier = None
        wait_store = None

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
        host.suspend_checker = lambda _task_id: ("job:active",)
        await host._suspend_environment_for_waiting("task-wait")
        assert "task-wait" in host._environment_leases
        assert host.last_suspend_decision is not None
        assert host.last_suspend_decision.allowed is False
        host.suspend_checker = lambda _task_id: ()
        await host._suspend_environment_for_waiting("task-wait")
        assert "task-wait" not in host._environment_leases
        await host._resume_environment_from_waiting("task-wait")
        resumed = host._environment_leases["task-wait"]
        value = (Path(resumed.instance.workspace_root) / "base.txt").read_text()
        await host._finish_environment_for_task("task-wait", True)
        await pool.close()
        return value

    assert asyncio.run(scenario()) == "waiting"


def test_session_affinity_persists_active_mapping(tmp_path: Path) -> None:
    path = tmp_path / "sessions.json"
    store = LocalSessionAffinityStore(path)
    store.put(SessionAffinity(
        session_id="session-affinity",
        workspace_id="workspace-affinity",
        principal_id="principal-1",
        project_id="project-1",
        active_environment_id="env-1",
        active_environment_lease_id="lease-env",
        active_workspace_lease_id="lease-ws",
        current_generation=3,
        current_snapshot_id="snap-3",
    ))
    reloaded = LocalSessionAffinityStore(path).get("session-affinity")

    assert reloaded is not None
    assert reloaded.workspace_id == "workspace-affinity"
    assert reloaded.current_generation == 3
    assert reloaded.active_environment_id == "env-1"


def test_workspace_mount_policy_copies_with_principal_authorization(
    tmp_path: Path,
) -> None:
    source = tmp_path / "external-data"
    source.mkdir()
    (source / "data.csv").write_text("value\n1\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    instance = EnvironmentInstance(
        instance_id="env-mount",
        contract_digest="digest",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        state=EnvironmentState.READY,
        workspace_root=str(workspace),
        backend="static",
        capabilities=EnvironmentCapabilities(
            backend="static",
            kind=EnvironmentKind.ISOLATED_WORKSPACE,
        ),
    )
    policy = WorkspaceMountPolicy(
        mount_id="mount-data",
        source=str(source),
        target="inputs/data",
        mode=WorkspaceMountMode.READ_ONLY,
        strategy=WorkspaceMountStrategy.COPY,
        owner_principal_id="principal-1",
    )
    results = apply_workspace_mounts(
        instance,
        (policy,),
        principal_id="principal-1",
        project_id="",
    )

    assert results[0].mounted
    assert (workspace / "inputs/data/data.csv").read_text() == "value\n1\n"
    try:
        apply_workspace_mounts(
            instance,
            (policy,),
            principal_id="principal-2",
            project_id="",
        )
    except WorkspaceMountError as exc:
        assert "不属于" in str(exc)
    else:
        raise AssertionError("未授权 Principal 不应挂载 Workspace")


def test_workspace_id_is_stable_across_environment_revisions() -> None:
    first = workspace_id_for_scope(
        project_id="project-1",
        session_id="session-1",
        principal_id="principal-1",
        contract_digest="revision-1",
    )
    second = workspace_id_for_scope(
        project_id="project-1",
        session_id="session-2",
        principal_id="principal-1",
        contract_digest="revision-2",
    )

    assert first == second


def test_restore_expectation_rejects_missing_snapshot() -> None:
    workspace = ProjectWorkspace(
        workspace_id="workspace-restore",
        generation=2,
        latest_continuation=WorkspaceContinuation(
            workspace_id="workspace-restore",
            generation=2,
        ),
    )

    with pytest.raises(RuntimeError, match="Snapshot"):
        _restore_expectation(
            workspace,
            workspace.latest_continuation,
            {},
        )


def test_workspace_retention_archives_idle_task_workspace(
    tmp_path: Path,
) -> None:
    store = LocalProjectWorkspaceStore(tmp_path / "workspaces.json")
    store.get_or_create(
        "workspace-retention",
        principal_id="principal-1",
        retention="task",
    )
    store.record_completion(
        "workspace-retention",
        environment_id="env-1",
    )
    reaper = WorkspaceRetentionReaper(
        store,
        policy=WorkspaceRetentionPolicy(task_ttl_seconds=1),
    )

    archived = reaper.reap(now=10**12)

    assert archived == ("workspace-retention",)
    workspace = store.get("workspace-retention")
    assert workspace is not None
    assert workspace.status.value == "archived"


def test_new_session_preempts_orphaned_workspace_lease(tmp_path: Path) -> None:
    store = LocalPartitionedProjectWorkspaceStore(tmp_path / "workspaces")
    store.get_or_create("workspace-orphan", principal_id="user-1")
    expires = 10**12
    store.acquire_lease(WorkspaceLease(
        lease_id="lease-old",
        workspace_id="workspace-orphan",
        task_id="task-old",
        session_id="session-old",
        principal_id="user-1",
        environment_id="env-old",
        expires_at=expires,
    ))
    workspace = store.get("workspace-orphan")
    assert workspace is not None

    old_state = SimpleNamespace(lease=None, status="interrupted")
    host = SimpleNamespace(
        workspace_store=store,
        task_runtime=SimpleNamespace(
            inspect=lambda task_id: old_state if task_id == "task-old" else None),
        environment_pool=SimpleNamespace(),
    )
    env_lease = SimpleNamespace(
        instance=SimpleNamespace(instance_id="env-new"),
        expires_at=expires,
    )
    acquisition = asyncio.run(
        EnvironmentStartMixin._acquire_workspace_lease(
            host,
            workspace,
            task_id="task-new",
            session_id="session-new",
            principal_id="user-1",
            environment_lease=env_lease,
        )
    )
    assert acquisition.takeover
    assert acquisition.lease.acquire_mode is WorkspaceLeaseAcquireMode.FORCE_PREEMPT
    assert acquisition.workspace.lease_task_id == "task-new"

    # 上一个任务仍持有 active lease 时不允许静默抢占
    store2 = LocalPartitionedProjectWorkspaceStore(tmp_path / "workspaces2")
    store2.get_or_create("workspace-active", principal_id="user-1")
    store2.acquire_lease(WorkspaceLease(
        lease_id="lease-active",
        workspace_id="workspace-active",
        task_id="task-active",
        session_id="session-active",
        principal_id="user-1",
        environment_id="env-active",
        expires_at=expires,
    ))
    active = store2.get("workspace-active")
    assert active is not None
    host2 = SimpleNamespace(
        workspace_store=store2,
        task_runtime=SimpleNamespace(
            inspect=lambda task_id: (
                SimpleNamespace(lease=object(), status="running")
                if task_id == "task-active" else None)),
        environment_pool=SimpleNamespace(),
    )
    with pytest.raises(WorkspaceLeaseConflict):
        asyncio.run(EnvironmentStartMixin._acquire_workspace_lease(
            host2,
            active,
            task_id="task-new",
            session_id="session-new",
            principal_id="user-1",
            environment_lease=env_lease,
        ))


def test_missing_or_terminal_task_state_preempts_stale_workspace_lease(
    tmp_path: Path,
) -> None:
    for index, old_state in enumerate((
        None,
        SimpleNamespace(lease=object(), status="completed"),
    )):
        store = LocalPartitionedProjectWorkspaceStore(
            tmp_path / f"workspaces-{index}")
        store.get_or_create("workspace-stale", principal_id="user-1")
        expires = 10**12
        store.acquire_lease(WorkspaceLease(
            lease_id="lease-old",
            workspace_id="workspace-stale",
            task_id="task-old",
            session_id="session-old",
            principal_id="user-1",
            environment_id="env-old",
            expires_at=expires,
        ))
        workspace = store.get("workspace-stale")
        assert workspace is not None
        host = SimpleNamespace(
            workspace_store=store,
            task_runtime=SimpleNamespace(inspect=lambda _task_id: old_state),
            environment_pool=SimpleNamespace(),
        )
        env_lease = SimpleNamespace(
            instance=SimpleNamespace(instance_id="env-new"),
            expires_at=expires,
        )
        acquisition = asyncio.run(
            EnvironmentStartMixin._acquire_workspace_lease(
                host,
                workspace,
                task_id="task-new",
                session_id="session-new",
                principal_id="user-1",
                environment_lease=env_lease,
            )
        )
        assert acquisition.lease.acquire_mode is WorkspaceLeaseAcquireMode.FORCE_PREEMPT
        assert acquisition.workspace.lease_task_id == "task-new"


def test_release_failure_clears_stale_workspace_lease(tmp_path: Path) -> None:
    store = LocalPartitionedProjectWorkspaceStore(tmp_path / "workspaces")
    store.get_or_create("workspace-release", principal_id="user-1")
    store.acquire_lease(WorkspaceLease(
        lease_id="lease-release",
        workspace_id="workspace-release",
        task_id="task-release",
        session_id="session-release",
        principal_id="user-1",
        environment_id="env-release",
        expires_at=10**12,
    ))
    workspace = store.get("workspace-release")
    assert workspace is not None

    async def fail_release(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("boom")

    class Host(EnvironmentFinishMixin):
        environment_lifecycle = SimpleNamespace()
        environment_pool = SimpleNamespace(release=fail_release)
        workspace_store = store
        last_close_errors: tuple[str, ...] = ()

    lease = SimpleNamespace(
        contract=SimpleNamespace(
            persistence=SimpleNamespace(retain_workspace=True)),
        metadata={
            "workspace_id": workspace.workspace_id,
            "workspace_lease_id": "lease-release",
            "workspace_generation": workspace.generation,
            "execution_epoch": 0,
            "fence_token": "",
        },
        task_id="task-release",
        session_id="session-release",
        instance=SimpleNamespace(
            instance_id="env-release",
            contract_digest="digest",
            backend="seatbelt",
        ),
    )
    host = Host()
    asyncio.run(EnvironmentFinishMixin._finish_environment_lease(
        host, lease, False))
    updated = store.get(workspace.workspace_id)
    assert updated is not None
    assert updated.lease_id == ""
    assert updated.status.value == "idle"
    assert any("environment lifecycle: RuntimeError: boom" in item
               for item in host.last_close_errors)
