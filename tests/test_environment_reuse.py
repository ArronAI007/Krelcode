"""Environment reuse tickets, cleanup certificates and dependency deltas."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from krelcode.contracts.environment_dependency import DependencyDelta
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
from krelcode.contracts.environment_runtime import ResetMode
from krelcode.contracts.environment_template import EnvironmentTemplateManifest
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.pool import EnvironmentPool
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.state.storage.dependency_delta_store import LocalDependencyDeltaStore
from krelcode.state.storage.project_workspace_store import LocalProjectWorkspaceStore


def _contract() -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="reuse-template",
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


def _template() -> EnvironmentTemplateManifest:
    contract = _contract()
    return EnvironmentTemplateManifest(
        template_id="coding-template",
        version="1.2.0",
        contract=contract,
        dependency_lock_digest="lock-1",
        readiness_probe_version="probe-1",
        test_cases=("reuse-smoke",),
        conformance={"passed": True},
        metadata={"contract_digest": contract.digest},
    ).publish()


def _setup(tmp_path: Path) -> tuple[
    EnvironmentPool,
    LocalProjectWorkspaceStore,
    EnvironmentTemplateManifest,
]:
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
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
        artifact_store=LocalArtifactStore(
            tmp_path / ".krelcode" / "artifacts"),
        strict_contract=False,
        workspace_root=source,
    )
    workspace_store = LocalProjectWorkspaceStore(
        tmp_path / ".krelcode" / "workspaces.json")
    pool = EnvironmentPool(
        provisioner,
        lifecycle,
        max_idle_per_contract=2,
        workspace_store=workspace_store,
        require_workspace_ownership=True,
    )
    return pool, workspace_store, _template()


def _ticket(
    template: EnvironmentTemplateManifest,
    *,
    task_id: str,
    snapshot_id: str = "",
    snapshot_digest: str = "",
) -> EnvironmentReuseTicket:
    return EnvironmentReuseTicket(
        ticket_id="",
        template_id=template.template_id,
        template_version=template.version,
        template_digest=template.digest,
        contract_digest=template.contract.digest,
        workspace_id="workspace-reuse",
        task_id=task_id,
        tenant_id="tenant-1",
        principal_id="principal-1",
        project_id="project-1",
        rollout_id=f"rollout-{task_id}",
        base_snapshot_id=snapshot_id,
        base_snapshot_digest=snapshot_digest,
        reset_mode=ResetMode.SNAPSHOT_RESTORE,
        reset_generation=1,
        readiness_probe_version="probe-1",
        expires_at=10**12,
    )


def test_acquire_template_requires_matching_workspace_ownership(
    tmp_path: Path,
) -> None:
    pool, workspace_store, template = _setup(tmp_path)
    workspace_store.get_or_create(
        "workspace-reuse",
        principal_id="principal-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )

    async def scenario() -> str:
        lease = await pool.acquire_template(
            template,
            _ticket(template, task_id="task-ok"),
        )
        return str(lease.instance.metadata.get("template_version"))

    assert asyncio.run(scenario()) == "1.2.0"

    async def mismatch() -> None:
        ticket = EnvironmentReuseTicket(
            ticket_id="",
            template_id=template.template_id,
            template_version=template.version,
            template_digest=template.digest,
            contract_digest=template.contract.digest,
            workspace_id="workspace-reuse",
            task_id="task-denied",
            tenant_id="tenant-1",
            principal_id="other-principal",
            project_id="project-1",
            expires_at=10**12,
        )
        await pool.acquire_template(template, ticket)

    with pytest.raises(PermissionError):
        asyncio.run(mismatch())
    assert pool.metrics_snapshot().reuse_rejected_ownership >= 1


def test_cleanup_certificate_allows_pinned_snapshot_reuse(
    tmp_path: Path,
) -> None:
    pool, workspace_store, template = _setup(tmp_path)
    workspace_store.get_or_create(
        "workspace-reuse",
        principal_id="principal-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )

    async def scenario() -> tuple:
        first = await pool.acquire_template(
            template,
            _ticket(template, task_id="task-1"),
        )
        snapshot = await pool.snapshot(
            first,
            purpose="prepared",
            created_by="test",
        )
        root = Path(first.instance.workspace_root)
        (root / "base.txt").write_text("dirty")
        completion = await pool.release(
            first,
            success=True,
            keep_for_reuse=True,
            reset_snapshot=snapshot,
            cleanup_evidence={
                "external_state_reset": True,
                "readiness_passed": True,
            },
        )
        second = await pool.acquire_template(
            template,
            _ticket(
                template,
                task_id="task-2",
                snapshot_id=snapshot.snapshot_id,
                snapshot_digest=snapshot.workspace_digest,
            ),
            restore_snapshot=snapshot,
        )
        value = (Path(second.instance.workspace_root) / "base.txt").read_text()
        await pool.release(second, success=True)
        return completion, second, value

    completion, second, value = asyncio.run(scenario())

    assert completion.cleanup_evidence["workspace_reset_digest"]
    certificate = completion.cleanup_evidence["cleanup_certificate"]
    assert isinstance(certificate, dict)
    assert certificate["reusable"] is True
    assert certificate["template_digest"] == template.digest
    assert certificate["mounts_unmounted"] is True
    assert certificate["network_rules_cleared"] is True
    assert certificate["browser_state_cleared"] is True
    assert certificate["credentials_rebound"] is True
    assert certificate["user_data_absent"] is True
    assert certificate["shared_cache_sanitized"] is True
    assert certificate["isolation_attestation_digest"]
    assert certificate["runtime_profile_digest"]
    assert second.metadata["pool_reuse"] is True
    assert second.metadata["template_version"] == "1.2.0"
    assert second.metadata["reset_generation"] >= 2
    assert value == "base"
    metrics = pool.metrics_snapshot()
    assert metrics.reuse_hits == 1
    assert metrics.snapshot_restore_ms_total >= 0
    assert metrics.preparation_saved_ms_total >= 0


def test_secure_pool_disposes_environment_without_cleanup_certificate(
    tmp_path: Path,
) -> None:
    pool, workspace_store, template = _setup(tmp_path)
    workspace_store.get_or_create(
        "workspace-reuse",
        principal_id="principal-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )

    async def scenario():
        lease = await pool.acquire_template(
            template,
            _ticket(template, task_id="task-no-cleanup"),
        )
        return await pool.release(
            lease,
            success=True,
            keep_for_reuse=True,
        )

    completion = asyncio.run(scenario())
    assert completion.disposed
    assert pool.metrics_snapshot().cleanup_failures == 1


def test_high_risk_environment_is_disposed_even_with_cleanup_evidence(
    tmp_path: Path,
) -> None:
    pool, workspace_store, template = _setup(tmp_path)
    workspace_store.get_or_create(
        "workspace-reuse",
        principal_id="principal-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )

    async def scenario():
        acquired = await pool.acquire_template(
            template,
            _ticket(template, task_id="task-high-risk"),
        )
        lease = replace(
            acquired,
            metadata={
                **dict(acquired.metadata),
                "risk": "high",
            },
        )
        return await pool.release(
            lease,
            success=True,
            keep_for_reuse=True,
            cleanup_evidence={
                "external_state_reset": True,
                "readiness_passed": True,
                "browser_state_cleared": True,
                "credentials_rebound": True,
                "user_data_absent": True,
                "shared_cache_sanitized": True,
            },
        )

    completion = asyncio.run(scenario())

    assert completion.disposed is True
    assert completion.cleanup_evidence["reuse_decision"]["allowed"] is False
    assert "high-risk" in completion.cleanup_evidence["reuse_decision"]["reason"]


def test_unconfirmed_side_effects_block_idle_reuse(tmp_path: Path) -> None:
    pool, workspace_store, template = _setup(tmp_path)
    workspace_store.get_or_create(
        "workspace-reuse",
        principal_id="principal-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )

    async def scenario():
        lease = await pool.acquire_template(
            template,
            _ticket(template, task_id="task-uncertain-side-effect"),
        )
        snapshot = await pool.snapshot(
            lease,
            purpose="prepared",
            created_by="test",
        )
        return await pool.release(
            lease,
            success=True,
            keep_for_reuse=True,
            reset_snapshot=snapshot,
            cleanup_evidence={
                "external_state_reset": True,
                "readiness_passed": True,
                "unconfirmed_side_effects": ["deploy result unknown"],
            },
        )

    completion = asyncio.run(scenario())

    assert completion.disposed
    assert "deploy result unknown" in str(completion.cleanup_evidence)


def test_idle_environment_is_not_reused_across_template_versions(
    tmp_path: Path,
) -> None:
    pool, workspace_store, template = _setup(tmp_path)
    workspace_store.get_or_create(
        "workspace-reuse",
        principal_id="principal-1",
        tenant_id="tenant-1",
        project_id="project-1",
    )
    next_template = EnvironmentTemplateManifest(
        template_id=template.template_id,
        version="1.3.0",
        contract=template.contract,
        dependency_lock_digest="lock-2",
        readiness_probe_version="probe-1",
        test_cases=template.test_cases,
        conformance={"passed": True},
        metadata={"contract_digest": template.contract.digest},
    ).publish()

    async def scenario() -> tuple[str, str]:
        first = await pool.acquire_template(
            template,
            _ticket(template, task_id="task-version-1"),
            load_profile="tool_execution",
        )
        snapshot = await pool.snapshot(
            first,
            purpose="prepared",
            created_by="test",
        )
        await pool.release(
            first,
            success=True,
            keep_for_reuse=True,
            reset_snapshot=snapshot,
            cleanup_evidence={
                "external_state_reset": True,
                "readiness_passed": True,
            },
        )
        second = await pool.acquire_template(
            next_template,
            _ticket(next_template, task_id="task-version-2"),
            load_profile="tool_execution",
        )
        await pool.release(second, success=True)
        return first.instance.instance_id, second.instance.instance_id

    first_environment_id, second_environment_id = asyncio.run(scenario())

    assert second_environment_id != first_environment_id
    assert (
        pool.metrics_snapshot().reuse_rejected_template_mismatch >= 1
    )


def test_dependency_delta_promotion_candidate(tmp_path: Path) -> None:
    store = LocalDependencyDeltaStore(tmp_path / "dependencies.jsonl")
    for index in range(3):
        store.record(DependencyDelta(
            task_id=f"task-{index}",
            base_template_id="coding-template",
            base_template_version="1.2.0",
            added_packages=("pytest==8.4.0",),
            install_steps=("python -m pip install pytest==8.4.0",),
            install_duration_ms=1200,
            success=True,
        ))

    candidates = store.promotion_candidates(
        min_occurrences=3,
        min_success_rate=0.8,
    )

    assert len(candidates) == 1
    assert candidates[0].occurrences == 3
    assert candidates[0].install_duration_ms_average == 1200
