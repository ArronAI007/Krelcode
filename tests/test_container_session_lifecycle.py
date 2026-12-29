"""Persistent container session lifecycle: bind workspace, retain on failure."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.environment import (
    EnvironmentContract,
    EnvironmentImage,
    EnvironmentKind,
    NetworkMode,
    NetworkPolicy,
)
from krelcode.contracts.environment_models import (
    CleanupMode,
    CleanupPolicy,
    EnvironmentResourceLimits,
    PersistencePolicy,
)
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.execution.safety.sandbox_runtime import (
    ContainerRunResult,
    ContainerSessionManager,
    SandboxRuntimePolicy,
)
from krelcode.scheduling.runtime.environment.lifecycle import (
    EnvironmentLifecycleDriver,
)
from krelcode.scheduling.runtime.environment.local import (
    LocalEnvironmentProvisioner,
)
from krelcode.state.storage.artifact_store import LocalArtifactStore


def _contract(*, on_success: CleanupMode = CleanupMode.KEEP) -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="container-lifecycle",
        kind=EnvironmentKind.CONTAINER,
        image=EnvironmentImage(reference="python:3.12-slim"),
        network=NetworkPolicy(
            mode=NetworkMode.DENY, require_enforcement=False),
        resources=EnvironmentResourceLimits(
            cpu_seconds=30, memory_mb=256, storage_mb=100, process_limit=32),
        cleanup=CleanupPolicy(
            on_success=on_success,
            on_failure=CleanupMode.KEEP,
        ),
        persistence=PersistencePolicy(
            snapshot_on_start=True,
            snapshot_on_complete=False,
            snapshot_on_failure=True,
        ),
        metadata={
            "persistent_container_session": True,
            "minimum_isolation": "static",
        },
    )


def _setup(tmp_path: Path, calls: list[list[str]], *, backend: str = "static"):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "app.py").write_text("value = 1\n")
    provisioner = LocalEnvironmentProvisioner(
        workspace,
        sandbox=ExecutionSandbox(
            workspace,
            backend=backend,
            network=False,
            resource_limits=SandboxResourceLimits(
                cpu_seconds=30,
                memory_mb=256,
                storage_mb=100,
                process_limit=32,
            ),
        ),
        state_root=tmp_path / ".krelcode" / "environments",
    )

    def runner(argv, timeout):
        calls.append(list(argv))
        if argv[1:2] == ["run"]:
            return ContainerRunResult(0, stdout="container-id-1\n")
        return ContainerRunResult(0)

    manager = ContainerSessionManager(
        SandboxRuntimePolicy(SandboxResourceLimits(memory_mb=256)),
        runner=runner,
    )
    lifecycle = EnvironmentLifecycleDriver(
        provisioner,
        artifact_store=LocalArtifactStore(
            tmp_path / ".krelcode" / "artifacts"),
        workspace_root=workspace,
        strict_contract=False,
        container_sessions=manager,
    )
    return lifecycle


def test_failed_container_task_retains_container_and_workspace_snapshot(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    calls: list[list[str]] = []
    lifecycle = _setup(tmp_path, calls, backend="container")

    async def scenario():
        lease = await lifecycle.start(
            _contract(), task_id="task-fail", session_id="session-1")
        debug_file = Path(lease.instance.workspace_root) / "debug.txt"
        debug_file.write_text("container crash evidence")
        completion = await lifecycle.finish(
            lease, success=False, actor="test")
        return lease, completion

    lease, completion = asyncio.run(scenario())
    assert calls[0][:2] == ["/usr/bin/docker", "run"]
    # Host isolated workspace is bind-mounted so Krelcode snapshots see edits.
    workspace_root = str(Path(lease.instance.workspace_root).resolve())
    assert f"{workspace_root}:/workspace:rw" in calls[0]
    assert any(argv[1:2] == ["stop"] for argv in calls)
    assert not any(argv[1:2] == ["rm"] for argv in calls)
    assert completion.disposed is False
    assert completion.snapshot_id
    assert completion.snapshot_ref is not None
    assert completion.snapshot_ref.purpose == "task_failure"
    assert (Path(lease.instance.workspace_root) / "debug.txt").read_text() == (
        "container crash evidence")
    assert (
        Path(completion.snapshot_ref.path) / "debug.txt"
    ).read_text() == "container crash evidence"
    inspect = getattr(lifecycle.provisioner, "inspect")
    container = inspect(lease.instance.instance_id).metadata.get(
        "container_session")
    assert isinstance(container, dict)
    assert container["state"] == "retained"


def test_successful_container_task_removes_container_but_keeps_bind_workspace(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setattr(
        "krelcode.execution.safety.sandbox_runtime.shutil.which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    calls: list[list[str]] = []
    lifecycle = _setup(tmp_path, calls, backend="container")

    async def scenario():
        lease = await lifecycle.start(
            _contract(on_success=CleanupMode.ON_SUCCESS),
            task_id="task-ok",
            session_id="session-2",
        )
        return await lifecycle.finish(lease, success=True, actor="test")

    completion = asyncio.run(scenario())
    assert completion.disposed is True
    assert any(argv[1:2] == ["rm"] for argv in calls)
    # Bind mount means no named volume removal command is issued.
    assert not any(argv[1:2] == ["volume"] for argv in calls)
