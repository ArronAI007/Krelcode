"""Task-scoped MCP runtime, dynamic roots and Environment cleanup."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from krelcode.contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentInstance,
    EnvironmentKind,
    EnvironmentState,
)
from krelcode.contracts.environment_models import (
    EnvironmentContract,
    EnvironmentWorkspacePolicy,
)
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.execution.mcp.supervisor import MCPSupervisor, config_from_spec
from krelcode.execution.mcp.task_runtime import TaskMCPRuntime
from krelcode.scheduling.runtime.environment.resources import EnvironmentResourceRegistry
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry

STUB = Path(__file__).parent / "mcp_stub_server.py"


def test_mcp_task_runtime_contract_fields() -> None:
    config = config_from_spec("stub", {
        "command": sys.executable,
        "args": [str(STUB)],
        "lifecycle": "task",
        "environment": "code",
        "runtime": {
            "idle_ttl_seconds": 45,
            "max_instances": 2,
            "required_features": ["code_execution"],
            "workspace_access": "read_write",
            "allowed_read_roots": [str(STUB.parent)],
        },
    })

    assert config is not None
    assert config.lifecycle == "task"
    assert config.environment_template == "code"
    assert config.idle_ttl_seconds == 45
    assert config.max_instances == 2
    assert config.required_features == ("code_execution",)
    assert config.allowed_read_roots == (str(STUB.parent),)


def test_task_mcp_binds_environment_roots_and_unregisters_on_cleanup(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry()
    resources = EnvironmentResourceRegistry()
    supervisor = MCPSupervisor(registry, log=lambda _line: None)
    runtime = TaskMCPRuntime(
        supervisor,
        registry,
        resources,
        sandbox=ExecutionSandbox(
            tmp_path,
            backend="static",
            resource_limits=SandboxResourceLimits(
                cpu_seconds=30,
                memory_mb=512,
                storage_mb=100,
                process_limit=32,
            ),
        ),
        log=lambda _line: None,
    )
    supervisor.attach_task_runtime(runtime)
    contract = EnvironmentContract(
        environment_id="task-code",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        workspace=EnvironmentWorkspacePolicy(enabled=True),
        metadata={
            "template": "code",
            "required_features": ["code_execution"],
        },
    )
    instance = EnvironmentInstance(
        instance_id="env-task-mcp",
        contract_digest=contract.digest,
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        state=EnvironmentState.READY,
        workspace_root=str(tmp_path),
        backend="static",
        capabilities=EnvironmentCapabilities(
            backend="static",
            kind=EnvironmentKind.ISOLATED_WORKSPACE,
            supports_code_execution=True,
        ),
        metadata={"environment_contract": contract.to_dict()},
    )

    async def scenario() -> None:
        await supervisor.sync({"stub": {
            "command": sys.executable,
            "args": [str(STUB)],
            "lifecycle": "task",
            "environment": "code",
            "owner": "task-platform",
            "version": "3.0",
            "runtime": {
                "required_features": ["code_execution"],
                "allowed_read_roots": [str(STUB.parent)],
            },
            "timeout": 15,
        }})
        await runtime.bind_environment(instance)
        assert "stub__echo" in registry.names()
        tool = registry.get("stub__list_roots")
        assert tool is not None
        result = await tool.execute(
            {}, ToolContext(workspace_root=tmp_path))
        assert tmp_path.as_uri() in result.content
        assert any(
            item["name"] == "stub" and item["alive"]
            for item in supervisor.status()
        )
        status = next(
            item for item in supervisor.status()
            if item["name"] == "stub")
        assert status["health_status"] == "healthy"
        assert status["health"]["layers"]
        assert status["lifecycle"] == "task"
        assert status["owner"] == "task-platform"
        assert status["declared_version"] == "3.0"
        assert status["source"] == "project_config"
        await resources.close_environment(instance.instance_id)
        assert "stub__echo" not in registry.names()
        await supervisor.close_all()

    asyncio.run(scenario())


def test_global_mcp_roots_rebind_to_current_task_workspace(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry()
    supervisor = MCPSupervisor(registry, log=lambda _line: None)

    async def scenario() -> None:
        await supervisor.sync({"stub": {
            "command": sys.executable,
            "args": [str(STUB)],
            "timeout": 15,
        }})
        supervisor.rebind_roots(tmp_path)
        tool = registry.get("stub__list_roots")
        assert tool is not None
        result = await tool.execute(
            {}, ToolContext(workspace_root=tmp_path))
        assert tmp_path.as_uri() in result.content
        await supervisor.close_all()

    asyncio.run(scenario())
