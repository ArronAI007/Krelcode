"""Task-level Environment lifecycle, artifacts, pools and reaping."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from krelcode.contracts.environment import EnvironmentCapabilities
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.core.events import EnvironmentLifecycleChanged, EventBus
from krelcode.contracts.environment_models import (
    CleanupMode,
    CleanupPolicy,
    EnvironmentContract,
    EnvironmentImage,
    EnvironmentKind,
    EnvironmentResourceLimits,
    FilesystemMount,
    MountMode,
    NetworkMode,
    NetworkPolicy,
    PackageRequirement,
    PersistencePolicy,
)
from krelcode.scheduling.runtime.environment.artifacts import EnvironmentArtifactTransfer
from krelcode.scheduling.runtime.environment.conformance import EnvironmentContractConformance
from krelcode.scheduling.runtime.environment.events import EnvironmentAuditLog, EnvironmentBusEventSink, EnvironmentEventRecorder
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver, EnvironmentLifecycleError
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.pool import EnvironmentPool
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.storage.artifact_store import LocalArtifactStore


def isolated_contract(
    *,
    cleanup: CleanupMode = CleanupMode.ON_SUCCESS,
    snapshot_on_complete: bool = True,
) -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="test-isolated",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        image=EnvironmentImage(),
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
            on_success=cleanup,
            on_failure=cleanup,
            require_artifact_transfer=True,
        ),
        persistence=PersistencePolicy(
            snapshot_on_start=True,
            snapshot_on_complete=snapshot_on_complete,
        ),
    )


def test_lifecycle_transfers_artifacts_and_keeps_snapshot(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "src").mkdir()
    (workspace / "src" / "app.py").write_text("print('ok')\n")
    provisioner = LocalEnvironmentProvisioner(
        workspace,
        sandbox=ExecutionSandbox(
            workspace,
            backend="static",
            network=False,
            resource_limits=SandboxResourceLimits(
                cpu_seconds=30,
                memory_mb=512,
                storage_mb=100,
                process_limit=32,
            ),
        ),
        state_root=tmp_path / ".krelcode" / "environments",
    )
    artifacts = LocalArtifactStore(tmp_path / ".krelcode" / "artifacts")
    audit_path = tmp_path / ".krelcode" / "environment-events.jsonl"
    lifecycle = EnvironmentLifecycleDriver(
        provisioner,
        artifact_store=artifacts,
        event_recorder=EnvironmentEventRecorder(
            EnvironmentAuditLog(audit_path)),
        workspace_root=workspace,
    )

    async def scenario():
        lease = await lifecycle.start(
            isolated_contract(),
            task_id="task-1",
            session_id="session-1",
        )
        instance_workspace = Path(lease.instance.workspace_root)
        artifact = instance_workspace / "artifacts" / "report.txt"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("result")
        evidence = instance_workspace / "evidence" / "test.txt"
        evidence.parent.mkdir(parents=True)
        evidence.write_text("passed")
        completion = await lifecycle.finish(
            lease, success=True, actor="test")
        return lease, completion

    lease, completion = asyncio.run(scenario())

    assert completion.disposed
    assert len(completion.artifacts) == 2
    assert completion.snapshot_id
    snapshot = next(
        (tmp_path / ".krelcode" / "environments" / "_snapshots").rglob(
            "snapshot.json"))
    assert snapshot.is_file()
    assert not (
        tmp_path / ".krelcode" / "environments"
        / lease.instance.instance_id / "snapshots"
    ).exists()
    events = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
    ]
    assert {item["action"] for item in events} >= {
        "create", "prepare", "artifact_transfer", "snapshot", "dispose",
    }
    assert all(item["phase"] != "other" for item in events)
    assert all(
        item["duration_ms"] is not None and item["duration_ms"] >= 0
        for item in events
        if item["action"] in {
            "create", "prepare", "artifact_transfer", "snapshot", "dispose",
        }
    )


def test_contract_conformance_fails_closed_for_unsupported_fields() -> None:
    contract = EnvironmentContract(
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        mounts=(FilesystemMount("/host/data", "/data"),),
        packages=(PackageRequirement("pandas", "2.2"),),
        network=NetworkPolicy(
            mode=NetworkMode.ALLOWLIST,
            allowed_domains=("example.com",),
            require_enforcement=True,
        ),
    )
    capabilities = EnvironmentCapabilities(
        backend="static",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        supports_isolated_workspace=True,
        network_isolation=False,
        domain_egress_control=False,
        supports_mounts=False,
        supports_packages=False,
    )
    report = EnvironmentContractConformance().check(
        contract, capabilities)

    assert not report.allowed
    assert any("FilesystemMount" in item for item in report.errors)
    assert any("PackageRequirement" in item for item in report.errors)
    assert any("network.allowlist" in item for item in report.errors)

    lifecycle = EnvironmentLifecycleDriver(
        LocalEnvironmentProvisioner(Path("/tmp/nonexistent")),
        strict_contract=True,
    )
    with __import__("pytest").raises(EnvironmentLifecycleError):
        asyncio.run(lifecycle.start(contract, task_id="task-1"))


def test_environment_pool_reset_fork_and_idle_reaping(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "file.txt").write_text("base")
    provisioner = LocalEnvironmentProvisioner(
        workspace,
        sandbox=ExecutionSandbox(
            workspace,
            backend="static",
            network=False,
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
        strict_contract=False,
        workspace_root=workspace,
    )
    pool = EnvironmentPool(
        provisioner,
        lifecycle,
        max_idle_per_contract=2,
        idle_ttl_seconds=1,
    )
    contract = isolated_contract(
        cleanup=CleanupMode.KEEP,
        snapshot_on_complete=False,
    )

    async def scenario():
        lease = await pool.acquire(contract, task_id="task-1")
        await pool.release(
            lease, success=True, keep_for_reuse=True)
        reused = await pool.acquire(contract, task_id="task-2")
        assert reused.instance.instance_id == lease.instance.instance_id
        await pool.reset(reused)
        children = await pool.fork(reused, count=2)
        await pool.release(reused, success=True, keep_for_reuse=True)
        for child in children:
            await pool.release(child, success=True)
        reaped = await pool.reap_idle(now=10**12)
        return reused, children, reaped

    reused, children, reaped = asyncio.run(scenario())

    assert len(children) == 2
    assert reused.instance.instance_id in reaped


def test_artifact_transfer_rejects_missing_store_when_required(
    tmp_path: Path,
) -> None:
    instance_workspace = tmp_path / "workspace"
    artifacts = instance_workspace / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / "result.txt").write_text("result")
    provisioner = LocalEnvironmentProvisioner(instance_workspace)
    instance = asyncio.run(provisioner.create(
        __import__(
            "krelcode.contracts.environment",
            fromlist=["EnvironmentCreateRequest"],
        ).EnvironmentCreateRequest(
            contract=EnvironmentContract(
                kind=EnvironmentKind.LOCAL_WORKSPACE,
                network=NetworkPolicy(require_enforcement=False),
            )
        )
    ))

    with __import__("pytest").raises(Exception, match="ArtifactStore"):
        asyncio.run(EnvironmentArtifactTransfer(None).transfer(instance))


def test_lifecycle_records_are_projected_to_typed_agent_events(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    provisioner = LocalEnvironmentProvisioner(
        workspace,
        sandbox=ExecutionSandbox(
            workspace,
            backend="static",
            network=False,
            resource_limits=SandboxResourceLimits(
                cpu_seconds=30,
                memory_mb=512,
                storage_mb=100,
                process_limit=32,
            ),
        ),
        state_root=tmp_path / ".krelcode" / "environments",
    )
    bus = EventBus()
    received: list[EnvironmentLifecycleChanged] = []
    bus.subscribe(
        lambda event: received.append(event)
        if isinstance(event, EnvironmentLifecycleChanged) else None
    )
    lifecycle = EnvironmentLifecycleDriver(
        provisioner,
        event_recorder=EnvironmentEventRecorder(
            EnvironmentBusEventSink(bus)),
        workspace_root=workspace,
    )

    async def scenario() -> None:
        lease = await lifecycle.start(
            isolated_contract(
                cleanup=CleanupMode.KEEP,
                snapshot_on_complete=False,
            ),
            task_id="task-events",
        )
        await lifecycle.finish(lease, success=True)

    asyncio.run(scenario())

    assert {"create", "prepare", "artifact_transfer"} <= {
        event.action for event in received
    }
    assert all(event.phase != "other" for event in received)
    assert all(
        event.duration_ms is not None and event.duration_ms >= 0
        for event in received
    )
    assert all(event.task_id == "task-events" for event in received)


def test_failure_retains_workspace_and_failure_snapshot_by_default(
    tmp_path: Path,
) -> None:
    assert CleanupPolicy().on_failure is CleanupMode.KEEP
    assert PersistencePolicy().snapshot_on_failure is True
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "tracked.py").write_text("original")
    provisioner = LocalEnvironmentProvisioner(
        workspace,
        sandbox=ExecutionSandbox(
            workspace,
            backend="static",
            network=False,
            resource_limits=SandboxResourceLimits(
                cpu_seconds=30,
                memory_mb=512,
                storage_mb=100,
                process_limit=32,
            ),
        ),
        state_root=tmp_path / ".krelcode" / "environments",
    )
    artifacts = LocalArtifactStore(tmp_path / ".krelcode" / "artifacts")
    lifecycle = EnvironmentLifecycleDriver(
        provisioner,
        artifact_store=artifacts,
        workspace_root=workspace,
    )
    contract = EnvironmentContract(
        environment_id="test-failure-retain",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        image=EnvironmentImage(),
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
            on_success=CleanupMode.ON_SUCCESS,
            on_failure=CleanupMode.KEEP,
        ),
        persistence=PersistencePolicy(
            snapshot_on_start=True,
            snapshot_on_complete=False,
            snapshot_on_failure=True,
        ),
    )

    async def scenario():
        lease = await lifecycle.start(
            contract, task_id="task-failure", session_id="session-1")
        debug_file = Path(lease.instance.workspace_root) / "debug.txt"
        debug_file.write_text("crash evidence")
        completion = await lifecycle.finish(
            lease, success=False, actor="test")
        return lease, completion

    lease, completion = asyncio.run(scenario())
    assert completion.disposed is False
    assert completion.snapshot_id
    assert completion.snapshot_ref is not None
    assert completion.snapshot_ref.purpose == "task_failure"
    assert (Path(lease.instance.workspace_root) / "debug.txt").read_text() == (
        "crash evidence")
    assert Path(completion.snapshot_ref.path).is_dir()
    assert (
        Path(completion.snapshot_ref.path) / "debug.txt"
    ).read_text() == "crash evidence"


def test_snapshot_excludes_ignored_workspace_state(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("ok")
    provisioner = LocalEnvironmentProvisioner(
        workspace,
        sandbox=ExecutionSandbox(
            workspace,
            backend="static",
            network=False,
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
        artifact_store=LocalArtifactStore(
            tmp_path / ".krelcode" / "artifacts"),
        workspace_root=workspace,
    )

    async def scenario():
        lease = await lifecycle.start(
            isolated_contract(snapshot_on_complete=False),
            task_id="task-snapshot",
            session_id="session-snapshot",
        )
        root = Path(lease.instance.workspace_root)
        (root / ".krelcode").mkdir()
        (root / ".krelcode" / "huge.bin").write_bytes(b"x" * 4096)
        snapshot = await provisioner.snapshot(
            lease.instance.instance_id,
            purpose="test_filtered",
        )
        return snapshot

    snapshot = asyncio.run(scenario())
    snapshot_workspace = Path(snapshot.path)
    assert (snapshot_workspace / "app.py").read_text() == "ok"
    assert not (snapshot_workspace / ".krelcode").exists()
    assert snapshot.size_bytes == len("ok")
