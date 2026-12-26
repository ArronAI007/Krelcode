"""Public Environment API, client SDK and HTTP gateway lifecycle tests."""

from __future__ import annotations

import asyncio
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Callable

import pytest

from krelcode.contracts.environment_api import (
    EnvironmentApiCreateRequest,
    EnvironmentApiException,
    EnvironmentErrorCode,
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
from krelcode.contracts.environment_template import EnvironmentTemplateManifest
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.scheduling.daemon.environment_gateway import EnvironmentHttpGateway
from krelcode.environment_sdk import EnvironmentClient, HttpEnvironmentClient
from krelcode.scheduling.runtime.environment.api import LocalEnvironmentApi
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.pool import EnvironmentPool
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.state.storage.environment_template_store import LocalEnvironmentTemplateRegistry
from krelcode.state.storage.project_workspace_store import LocalProjectWorkspaceStore


def _contract() -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="api",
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


def _setup(
    tmp_path: Path,
    *,
    workspace_fence_validator: Callable[
        [str, str, str, int, str], bool] | None = None,
) -> tuple[LocalEnvironmentApi, EnvironmentTemplateManifest]:
    source = tmp_path / "source"
    source.mkdir()
    (source / "README.md").write_text("base", encoding="utf-8")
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
    workspace_store = LocalProjectWorkspaceStore(tmp_path / "workspaces.json")
    workspace_store.get_or_create(
        "workspace-api",
        principal_id="principal-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )
    pool = EnvironmentPool(
        provisioner,
        lifecycle,
        workspace_store=workspace_store,
        require_workspace_ownership=True,
    )
    contract = _contract()
    registry = LocalEnvironmentTemplateRegistry(tmp_path / "templates.json")
    template = EnvironmentTemplateManifest(
        template_id="coding",
        version="1.0.0",
        contract=contract,
        readiness_probe_version="probe-1",
        test_cases=("api-smoke",),
        conformance={"passed": True},
        metadata={"contract_digest": contract.digest},
    ).publish()
    registry.put(template)
    registry.publish(template.template_id, template.version)
    return (
        LocalEnvironmentApi(
            pool=pool,
            template_registry=registry,
            workspace_store=workspace_store,
            workspace_fence_validator=workspace_fence_validator,
        ),
        registry.get(template.template_id, template.version),
    )


def _request(idempotency_key: str = "api-1") -> EnvironmentApiCreateRequest:
    return EnvironmentApiCreateRequest(
        template_id="coding",
        version="1.0.0",
        workspace_id="workspace-api",
        task_id="task-api",
        tenant_id="tenant-1",
        principal_id="principal-1",
        project_id="project-1",
        idempotency_key=idempotency_key,
        capability_grant=TaskCapabilityGrant(
            grant_id="",
            task_id="task-api",
            tenant_id="tenant-1",
            package_install=False,
            browser=False,
        ),
    )


def test_local_environment_api_exec_files_events_and_matrix(
    tmp_path: Path,
) -> None:
    api, template = _setup(tmp_path)
    assert template is not None
    client = EnvironmentClient(api)

    async def scenario():
        session = await client.create(_request())
        assert session.template_digest == template.digest
        assert client.lifecycle_matrix(session.environment_id).passed
        written = await client.write_file(
            session.environment_id,
            "notes/result.txt",
            "ok",
        )
        assert written.content == "ok"
        read = await client.read_file(
            session.environment_id,
            "notes/result.txt",
        )
        assert read.content == "ok"
        files = await client.list_files(
            session.environment_id,
            "notes",
        )
        assert files[0].kind == "file"
        executed = await client.execute(
            session.environment_id,
            "printf hello",
        )
        assert executed.exit_code == 0
        assert executed.stdout == "hello"
        assert executed.termination["termination"] == "success"
        assert executed.termination["root_pid"] > 0
        assert executed.termination["oom"] is False
        events = client.events(
            session.environment_id,
            after_sequence=0,
        )
        assert {item.event_type for item in events} >= {
            "environment.created",
            "environment.file_written",
            "environment.executed",
        }
        await client.release(session.environment_id)

    asyncio.run(scenario())


def test_environment_api_rejects_stale_workspace_writes(
    tmp_path: Path,
) -> None:
    allowed = False

    def validator(
        _task_id: str,
        _workspace_id: str,
        _lease_id: str,
        _execution_epoch: int,
        _fence_token: str,
    ) -> bool:
        return allowed

    api, _template = _setup(
        tmp_path,
        workspace_fence_validator=validator,
    )
    client = EnvironmentClient(api)

    async def scenario() -> None:
        nonlocal allowed
        session = await client.create(replace(
            _request("fence-api"),
            execution_epoch=1,
            fence_token="fence-api",
        ))
        with pytest.raises(EnvironmentApiException) as rejected:
            await client.write_file(
                session.environment_id,
                "blocked.txt",
                "stale",
            )
        assert rejected.value.error.code is (
            EnvironmentErrorCode.WORKSPACE_FENCE_REJECTED)
        allowed = True
        written = await client.write_file(
            session.environment_id,
            "allowed.txt",
            "current",
        )
        assert written.content == "current"
        await client.release(session.environment_id)

    asyncio.run(scenario())


def test_environment_http_gateway_and_sdk_cover_lifecycle(
    tmp_path: Path,
) -> None:
    api, _template = _setup(tmp_path)
    try:
        gateway = EnvironmentHttpGateway(api).start()
    except PermissionError:
        pytest.skip("test sandbox does not permit local TCP listeners")
    client = HttpEnvironmentClient(gateway.base_url)

    async def scenario():
        session = await client.create(_request("http-1"))
        inspected = await client.inspect(session.environment_id)
        assert inspected.environment_id == session.environment_id
        result = await client.execute(
            session.environment_id,
            "printf gateway",
        )
        assert result.stdout == "gateway"
        await client.write_file(
            session.environment_id,
            "gateway.txt",
            "ok",
        )
        assert (
            await client.read_file(
                session.environment_id, "gateway.txt")
        ).content == "ok"
        assert client.events(session.environment_id)
        with urllib.request.urlopen(
            f"{gateway.base_url}/v1/environments/"
            f"{session.environment_id}/events?stream=1"
        ) as response:
            stream = response.read().decode("utf-8")
        assert "environment.executed" in stream
        assert "environments" in {
            item["name"]
            for item in client.capacity_snapshot().get("resources", ())
        }
        await client.release(session.environment_id)

    try:
        asyncio.run(scenario())
    finally:
        gateway.stop()
