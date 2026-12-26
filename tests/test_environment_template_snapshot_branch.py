"""Versioned templates, verified snapshots, fork lineage and reset modes."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from krelcode.scheduling.benchmarks.behavior_models import BehaviorCase, BehaviorCheck, BehaviorMetric, BehaviorOutcome
from krelcode.scheduling.benchmarks.behavior_runner import BehaviorBenchmarkRunner
from krelcode.contracts.environment_models import (
    CleanupMode,
    CleanupPolicy,
    EnvironmentContract,
    EnvironmentImage,
    EnvironmentKind,
    EnvironmentResourceLimits,
    EnvironmentWorkspacePolicy,
    NetworkMode,
    NetworkPolicy,
    PersistencePolicy,
)
from krelcode.contracts.environment_reset import (
    ExternalResourceKind,
    ExternalStateResetPolicy,
    ExternalStateResetResult,
)
from krelcode.contracts.environment_runtime import ResetMode
from krelcode.contracts.environment_template import (
    EnvironmentTemplateManifest,
    EnvironmentTemplateStatus,
)
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.pool import EnvironmentPool
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.state.storage.environment_template_store import EnvironmentTemplateRegistryError, LocalEnvironmentTemplateRegistry


def _contract(*, metadata=None) -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="template-snapshot-test",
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
            on_success=CleanupMode.KEEP,
            on_failure=CleanupMode.KEEP,
        ),
        persistence=PersistencePolicy(
            snapshot_on_start=True,
            snapshot_on_complete=False,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
        metadata=metadata or {},
    )


def _provisioner(tmp_path: Path, contract: EnvironmentContract) -> tuple[
    LocalEnvironmentProvisioner,
    EnvironmentLifecycleDriver,
    EnvironmentPool,
]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    (workspace / "base.txt").write_text("base")
    sandbox = ExecutionSandbox(
        workspace,
        backend="static",
        resource_limits=SandboxResourceLimits(
            cpu_seconds=30,
            memory_mb=512,
            storage_mb=100,
            process_limit=32,
        ),
    )
    provisioner = LocalEnvironmentProvisioner(
        workspace,
        sandbox=sandbox,
        state_root=tmp_path / ".krelcode" / "environments",
    )
    lifecycle = EnvironmentLifecycleDriver(
        provisioner,
        artifact_store=LocalArtifactStore(
            tmp_path / ".krelcode" / "artifacts"),
        strict_contract=False,
        workspace_root=workspace,
    )
    pool = EnvironmentPool(provisioner, lifecycle, max_idle_per_contract=2)
    return provisioner, lifecycle, pool


def _template(
    contract: EnvironmentContract,
    version: str,
) -> EnvironmentTemplateManifest:
    return EnvironmentTemplateManifest(
        template_id="python-coding",
        version=version,
        owner="platform",
        description="versioned coding environment",
        contract=contract,
        image_digest="sha256:template-image",
        dependency_lock_digest=f"lock-{version}",
        readiness_probe_version="probe-1",
        test_cases=("template-smoke",),
        conformance={"passed": True},
        metadata={"contract_digest": contract.digest},
    )


def test_template_registry_publishes_immutable_versions_and_rolls_back(
    tmp_path: Path,
) -> None:
    registry = LocalEnvironmentTemplateRegistry(tmp_path / "templates.json")
    contract = _contract()
    first = registry.put(_template(contract, "1.0.0"))
    published_first = registry.publish("python-coding", "1.0.0")
    second = registry.put(_template(contract, "2.0.0"))
    registry.publish("python-coding", "2.0.0")

    assert first.status is EnvironmentTemplateStatus.DRAFT
    assert published_first.status is EnvironmentTemplateStatus.PUBLISHED
    assert registry.active_version("python-coding") == "2.0.0"
    rolled_back = registry.rollback("python-coding", "1.0.0")
    assert rolled_back.version == "1.0.0"
    assert registry.get("python-coding").version == "1.0.0"
    assert registry.get("python-coding", "2.0.0").version == second.version

    changed = replace(
        _template(contract, "1.0.0"),
        dependency_lock_digest="different",
    )
    with pytest.raises(EnvironmentTemplateRegistryError):
        registry.put(changed)


def test_behavior_runner_records_published_template_identity(
    tmp_path: Path,
) -> None:
    contract = _contract()
    template = _template(contract, "3.0.0").publish()
    registry = LocalEnvironmentTemplateRegistry(
        tmp_path / "templates.json")
    registry.put(template)

    async def execute(session) -> BehaviorOutcome:
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS,
                True,
                "template identity",
            )],
            answer="ok",
        )

    report = BehaviorBenchmarkRunner(
        lambda: MockProvider(scripted=[]),
        cases=(BehaviorCase(
            "template-runner",
            "template runner",
            lambda workspace, home: (),
            execute,
        ),),
        sandbox_backend="static",
        environment_template=template,
    ).run()

    assert report.profile["environment_template_id"] == "python-coding"
    assert report.profile["environment_template_version"] == "3.0.0"
    assert report.profile["environment_template_digest"] == template.digest


def test_snapshot_integrity_and_gc(tmp_path: Path) -> None:
    contract = _contract()
    provisioner, _, _ = _provisioner(tmp_path, contract)

    async def scenario() -> None:
        from krelcode.contracts.environment import EnvironmentCreateRequest

        instance = await provisioner.create(EnvironmentCreateRequest(
            contract=contract,
            task_id="snapshot-task",
        ))
        first = instance.snapshot_refs[0]
        assert first.size_bytes > 0
        assert first.object_count >= 1
        assert first.snapshot_manifest_digest
        assert first.workspace_layers
        assert first.workspace_layers["base_layer"]["layer_type"] == "base"
        assert first.workspace_layers["writable_layer"]["layer_type"] == (
            "writable")
        assert first.metadata["workspace_copy_strategy"] in {
            "copy", "reflink",
        }
        metrics = provisioner.workspace_storage_metrics()
        assert float(metrics["snapshot_prepare_ms"]) >= 0
        assert int(metrics["snapshot_copy_bytes"]) >= 0
        assert int(metrics["snapshot_cow_reused_bytes"]) >= 0

        second = await provisioner.snapshot(
            instance.instance_id,
            purpose="prepared",
            created_by="test",
        )
        assert second.parent_snapshot_id == first.snapshot_id
        removed = await provisioner.gc_snapshots(
            max_age_seconds=0,
            keep_latest_per_environment=1,
        )
        assert first.snapshot_id in removed
        assert second.snapshot_id not in removed

        replacement = await provisioner.create(EnvironmentCreateRequest(
            contract=contract,
            task_id="snapshot-restore-target",
            metadata={"skip_snapshot_on_start": True},
        ))
        restored = await provisioner.restore(replacement.instance_id, second)
        assert restored.workspace_root == replacement.workspace_root
        assert (Path(restored.workspace_root) / "base.txt").read_text() == "base"

        snapshot_file = Path(second.path) / "base.txt"
        snapshot_file.write_text("corrupted")
        with pytest.raises(Exception, match="Digest"):
            await provisioner.restore(instance.instance_id, second)

    asyncio.run(scenario())


def test_fork_creates_lineaged_writable_branches(tmp_path: Path) -> None:
    contract = _contract()
    _, _, pool = _provisioner(tmp_path, contract)

    async def scenario():
        parent = await pool.acquire(contract, task_id="parent-task")
        children = await pool.fork(
            parent,
            count=2,
            rollout_ids=("rollout-a", "rollout-b"),
            trace_ids=("trace-a", "trace-b"),
            branch_ids=("branch-a", "branch-b"),
            branch_validator=lambda _lease: {"passed": True},
        )
        first_root = Path(children[0].instance.workspace_root)
        second_root = Path(children[1].instance.workspace_root)
        first_root.joinpath("base.txt").write_text("branch-a")
        branches = pool.branches(
            parent_environment_id=parent.instance.instance_id)
        metrics = pool.metrics_snapshot()
        return children, branches, metrics, (
            second_root.joinpath("base.txt").read_text())

    children, branches, metrics, second_value = asyncio.run(scenario())

    assert len(children) == 2
    assert children[0].task_id != children[1].task_id
    assert {branch.branch_id for branch in branches} == {
        "branch-a", "branch-b"}
    assert all(branch.validation_passed for branch in branches)
    assert all(branch.parent_snapshot_id for branch in branches)
    assert metrics.forks == 2
    assert metrics.fork_validation_failures == 0
    assert second_value == "base"


def test_scripted_reset_and_external_state_reset(tmp_path: Path) -> None:
    contract = _contract(metadata={
        "reset_command": "printf reset > state.txt",
    })
    _, _, pool = _provisioner(tmp_path, contract)

    class ExternalReset:
        def __init__(self) -> None:
            self.reset_calls = 0
            self.cleanup_calls = 0

        async def reset(self, policy, *, rollout_id, branch_id=""):
            self.reset_calls += 1
            return ExternalStateResetResult(
                resource_id=policy.resource_id,
                success=True,
                evidence={"scope": dict(policy.isolation_scope)},
            )

        async def cleanup(self, policy, *, rollout_id, branch_id=""):
            self.cleanup_calls += 1
            return ExternalStateResetResult(
                resource_id=policy.resource_id,
                success=True,
                cleanup_done=True,
            )

    async def case_execute(session) -> BehaviorOutcome:
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS,
                True,
                "external reset completed",
            )],
            answer="ok",
        )

    external_reset = ExternalReset()
    report = BehaviorBenchmarkRunner(
        lambda: MockProvider(scripted=[]),
        cases=(BehaviorCase(
            "external-state",
            "external reset",
            lambda workspace, home: (),
            case_execute,
        ),),
        sandbox_backend="static",
        external_state_reset=external_reset,
        external_state_policies=(ExternalStateResetPolicy(
            resource_id="test-db",
            kind=ExternalResourceKind.DATABASE,
            provider="database-reset",
            isolation_scope={"schema": "eval_schema"},
            cleanup_required=True,
        ),),
    ).run()

    async def reset_scenario() -> tuple[str, bool]:
        lease = await pool.acquire(contract, task_id="scripted-reset")
        workspace = Path(lease.instance.workspace_root)
        (workspace / "state.txt").write_text("dirty")
        await pool.reset(lease, mode=ResetMode.SCRIPTED)
        value = (workspace / "state.txt").read_text()
        previous_environment_id = lease.instance.instance_id
        recreated = await pool.reset(lease, mode=ResetMode.RECREATE)
        return value, recreated.instance_id != previous_environment_id

    assert report.passed
    assert external_reset.reset_calls == 1
    assert external_reset.cleanup_calls == 1
    assert report.results[0].environment.metadata[
        "external_state_reset"][0]["success"] is True
    value, recreated = asyncio.run(reset_scenario())
    assert value == "reset"
    assert recreated
