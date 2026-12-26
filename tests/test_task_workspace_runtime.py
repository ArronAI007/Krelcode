"""Task workspace manifest, artifact preservation, templates and code execution."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.environment_models import (
    EnvironmentContract,
    EnvironmentImage,
    EnvironmentKind,
    EnvironmentResourceLimits,
    EnvironmentWorkspacePolicy,
    NetworkMode,
    NetworkPolicy,
)
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.contracts.environment_runtime import EnvironmentCompletion
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.scheduling.runtime.environment.templates import EnvironmentTemplateName, build_task_environment_contract
from krelcode.scheduling.runtime.environment.workspace import build_task_workspace_manifest, prepare_task_workspace, verify_task_workspace
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.code_execute import CodeExecuteTool


def _sandbox(workspace: Path) -> ExecutionSandbox:
    return ExecutionSandbox(
        workspace,
        backend="static",
        network=False,
        resource_limits=SandboxResourceLimits(
            cpu_seconds=30,
            memory_mb=2048,
            storage_mb=100,
            process_limit=512,
        ),
    )


def _contract() -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="task-workspace",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        image=EnvironmentImage(),
        network=NetworkPolicy(
            mode=NetworkMode.DENY,
            require_enforcement=False,
        ),
        resources=EnvironmentResourceLimits(
            cpu_seconds=30,
            memory_mb=2048,
            storage_mb=100,
            process_limit=512,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
    )


def test_task_workspace_manifest_detects_new_and_changed_files(
    tmp_path: Path,
) -> None:
    policy = EnvironmentWorkspacePolicy(enabled=True)
    manifest = prepare_task_workspace(
        tmp_path,
        policy,
        task_id="task-1",
        session_id="session-1",
    )
    (tmp_path / "inputs/data.csv").write_text("value\n1\n")
    (tmp_path / "scripts/clean.py").write_text("print('ok')\n")
    refreshed = build_task_workspace_manifest(
        tmp_path,
        policy,
        task_id="task-1",
        session_id="session-1",
    )
    verified = verify_task_workspace(
        tmp_path,
        policy,
        task_id="task-1",
        session_id="session-1",
    )

    assert manifest.task_id == "task-1"
    assert refreshed.counts_by_area() == {
        "inputs": 1,
        "scripts": 1,
    }
    assert verified.allowed
    assert "inputs" in verified.manifest.standard_directories

    (tmp_path / "inputs/data.csv").write_text("value\n2\n")
    changed = verify_task_workspace(
        tmp_path,
        policy,
        task_id="task-1",
        session_id="session-1",
    )
    assert not changed.allowed
    assert any("摘要已变化" in item for item in changed.errors)


def test_lifecycle_preserves_all_task_workspace_areas(tmp_path: Path) -> None:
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

    async def scenario() -> EnvironmentCompletion:
        lease = await lifecycle.start(
            _contract(),
            task_id="task-preserve",
            session_id="session-preserve",
        )
        root = Path(lease.instance.workspace_root)
        (root / "inputs/source.csv").write_text("value\n1\n")
        (root / "scripts/run.py").write_text("print('ok')\n")
        (root / "logs/run.log").write_text("ok\n")
        (root / "artifacts/report.txt").write_text("report\n")
        (root / "evidence/check.txt").write_text("passed\n")
        return await lifecycle.finish(lease, success=True, actor="test")

    completion = asyncio.run(scenario())

    names = {item.name for item in completion.artifacts}
    assert {
        "inputs/source.csv",
        "scripts/run.py",
        "logs/run.log",
        "artifacts/report.txt",
        "evidence/check.txt",
        "workspace.manifest.json",
    } <= names
    assert completion.workspace_manifest_id
    assert completion.workspace_verification["allowed"] is True


def test_aio_template_requires_isolated_shared_workspace() -> None:
    base = EnvironmentContract(
        kind=EnvironmentKind.LOCAL_WORKSPACE,
        network=NetworkPolicy(require_enforcement=False),
    )

    aio = build_task_environment_contract(
        base, EnvironmentTemplateName.AIO)

    assert aio.kind is EnvironmentKind.ISOLATED_WORKSPACE
    assert aio.workspace.enabled is True
    assert aio.metadata["template"] == "aio"
    assert aio.metadata["required_features"] == [
        "code_execution",
        "browser",
    ]


def test_code_execute_persists_script_log_and_output(tmp_path: Path) -> None:
    context = ToolContext(
        workspace_root=tmp_path,
        sandbox=_sandbox(tmp_path),
        sandbox_enabled=True,
    )

    result = asyncio.run(CodeExecuteTool().execute({
        "language": "python",
        "filename": "make_report.py",
        "code": (
            "from pathlib import Path\n"
            "Path('artifacts').mkdir(exist_ok=True)\n"
            "Path('artifacts/result.txt').write_text('42')\n"
            "print('generated')\n"
        ),
    }, context))

    assert not result.is_error
    assert result.data["script_path"] == "scripts/make_report.py"
    assert result.data["log_path"] == "logs/make_report.log"
    assert (tmp_path / "scripts/make_report.py").is_file()
    assert (tmp_path / "logs/make_report.log").is_file()
    assert (tmp_path / "artifacts/result.txt").read_text() == "42"
