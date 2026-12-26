"""Environment Contract negotiation, lifecycle and credential boundaries."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.decision.agent.turn.entry.runtime_adapter import as_turn_control
from krelcode.contracts.credentials import CredentialUseRequest
from krelcode.contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentContract,
    EnvironmentCreateRequest,
    EnvironmentIsolation,
    EnvironmentKind,
    NetworkMode,
    NetworkPolicy,
    PersistencePolicy,
    SecretDelivery,
    SecretReference,
)
from krelcode.contracts.environment_derivation import evaluate_environment_contract
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.core.messages import Message, ToolCall
from krelcode.contracts.identity import RuntimeSandboxBinding
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.tool import ToolContext, ToolServices
from krelcode.scheduling.runtime.environment import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.execution.safety.credentials import LocalCredentialBroker
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.execution.tools.builtin.run_command import RunCommandTool
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.tools.builtin.write_file import WriteFileTool


def _contract(kind: EnvironmentKind = EnvironmentKind.ISOLATED_WORKSPACE):
    return EnvironmentContract(
        environment_id="test-environment",
        kind=kind,
        network=NetworkPolicy(
            mode=NetworkMode.ALLOW,
            require_enforcement=False,
        ),
        persistence=PersistencePolicy(
            snapshot_on_start=True,
            snapshot_on_complete=True,
        ),
        metadata={"minimum_isolation": "static"},
    )


def test_environment_contract_round_trip_and_digest() -> None:
    contract = _contract()

    restored = EnvironmentContract.from_mapping(contract.to_dict())

    assert restored.digest == contract.digest
    assert restored.kind is EnvironmentKind.ISOLATED_WORKSPACE
    assert restored.persistence.snapshot_on_start is True


def test_domain_egress_requirement_fails_closed() -> None:
    contract = EnvironmentContract(
        network=NetworkPolicy(
            mode=NetworkMode.ALLOWLIST,
            allowed_domains=("example.com",),
            require_enforcement=True,
        ),
        metadata={"minimum_isolation": "static"},
    )
    capabilities = EnvironmentCapabilities(
        backend="static",
        kind=EnvironmentKind.LOCAL_WORKSPACE,
        isolation=EnvironmentIsolation.STATIC,
        network_isolation=False,
        domain_egress_control=False,
    )

    result = evaluate_environment_contract(contract, capabilities)

    assert result.allowed is False
    assert any("allowlist" in error for error in result.errors)


def test_isolated_environment_copy_snapshot_restore_and_dispose(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("value = 1\n", encoding="utf-8")
    (source / ".env").write_text("SECRET=1\n", encoding="utf-8")
    provisioner = LocalEnvironmentProvisioner(source)
    contract = _contract()

    async def scenario() -> None:
        created = await provisioner.create(EnvironmentCreateRequest(
            contract=contract,
            task_id="task-1",
            session_id="session-1",
        ))
        workspace = Path(created.workspace_root)
        assert workspace != source
        assert (workspace / "app.py").read_text() == "value = 1\n"
        assert not (workspace / ".env").exists()
        assert created.snapshot_refs

        (workspace / "app.py").write_text("value = 2\n", encoding="utf-8")
        snapshot = created.snapshot_refs[0]
        restored = await provisioner.restore(created.instance_id, snapshot)

        assert restored.state.value == "ready"
        assert (workspace / "app.py").read_text() == "value = 1\n"
        assert await provisioner.dispose(created.instance_id) is True
        assert not workspace.exists()

    asyncio.run(scenario())


def test_action_scoped_credential_grant_is_not_serialized() -> None:
    revoked: list[str] = []
    broker = LocalCredentialBroker(
        lambda reference, request: f"value-for-{reference.name}",
        on_revoke=lambda grant: revoked.append(grant.grant_id),
    )
    reference = SecretReference(
        name="SERVICE_TOKEN",
        reference="secret://service-token",
        delivery=SecretDelivery.ENV,
        allowed_tools=("run_command",),
    )

    async def scenario() -> None:
        grant = await broker.issue(CredentialUseRequest(
            references=(reference,),
            actor_id="user-1",
            tenant_id="tenant-1",
            tool_name="run_command",
            purpose="test",
        ))
        assert grant.secret_env["SERVICE_TOKEN"] == "value-for-SERVICE_TOKEN"
        assert "value-for" not in str(grant.to_dict())
        assert await broker.revoke(grant.grant_id) is True
        assert revoked == [grant.grant_id]

    asyncio.run(scenario())


def test_runtime_state_records_environment_digest() -> None:
    contract = _contract(EnvironmentKind.LOCAL_WORKSPACE)
    task = RuntimeTask(
        turn_id="turn-1",
        message="work",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="work"),
        sandbox=RuntimeSandboxBinding(
            backend="static",
            network=True,
            environment=contract,
        ),
    )

    class Executor(RuntimeTaskExecutorPort):
        async def execute(self, task: RuntimeTask) -> str:
            return "done"

    async def scenario() -> None:
        runtime = LocalTaskRuntime(autoload=False)
        handle = runtime.submit(task, Executor())
        try:
            assert runtime.inspect(handle.task_id).environment_digest == (
                contract.digest)
        finally:
            await runtime.cancel(handle.task_id)

    asyncio.run(scenario())


def test_run_command_uses_and_revokes_action_scoped_secret_env(
    tmp_path: Path,
) -> None:
    revoked: list[str] = []
    broker = LocalCredentialBroker(
        lambda reference, request: "runtime-secret",
        on_revoke=lambda grant: revoked.append(grant.grant_id),
    )
    contract = EnvironmentContract(
        kind=EnvironmentKind.LOCAL_WORKSPACE,
        network=NetworkPolicy(mode=NetworkMode.ALLOW),
        secrets=(
            SecretReference(
                name="SERVICE_TOKEN",
                reference="secret://service-token",
                allowed_tools=("run_command",),
            ),
        ),
        metadata={"minimum_isolation": "static"},
    )
    context = ToolContext(
        workspace_root=tmp_path,
        sandbox=ExecutionSandbox(
            tmp_path, backend="static", network=False),
        sandbox_enabled=True,
        environment=contract,
        services=ToolServices(credentials=broker),
    )

    async def scenario() -> None:
        result = await RunCommandTool().execute(
            {"command": "printf %s \"$SERVICE_TOKEN\""},
            context,
        )
        assert result.is_error is False
        assert result.content.endswith("runtime-secret")
        assert len(revoked) == 1

    asyncio.run(scenario())


def test_runtime_binding_rejects_unsatisfied_isolation(
    tmp_path: Path,
) -> None:
    sandbox = ExecutionSandbox(tmp_path, backend="static", network=False)
    loop = AgentLoop(
        llm=MockProvider(scripted=[]),
        registry=ToolRegistry(),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox=sandbox,
            sandbox_enabled=True,
        ),
        system_prompt="SYS",
    )
    contract = EnvironmentContract(
        kind=EnvironmentKind.LOCAL_WORKSPACE,
        network=NetworkPolicy(mode=NetworkMode.ALLOW),
        metadata={"minimum_isolation": "vm"},
    )
    binding = RuntimeSandboxBinding(
        backend="auto",
        network=False,
        environment=contract,
    )

    with pytest.raises(RuntimeError, match="隔离级别不足"):
        as_turn_control(loop).validate_sandbox_binding(binding)


def test_task_environment_binds_isolated_workspace_for_tool_execution(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text("value = 1\n", encoding="utf-8")
    provisioner = LocalEnvironmentProvisioner(source)
    contract = _contract()
    contract = replace(contract, kind=EnvironmentKind.ISOLATED_WORKSPACE)
    loop = AgentLoop(
        llm=MockProvider(scripted=[
            Message.assistant(tool_calls=[
                ToolCall(
                    "call-write",
                    "write_file",
                    {"path": "app.py", "content": "value = 2\n"},
                ),
            ]),
            "done",
        ]),
        registry=ToolRegistry([WriteFileTool()]),
        tool_context=ToolContext(
            workspace_root=source,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    runtime = AgentRuntime(
        loop,
        task_runtime=LocalTaskRuntime(autoload=False),
        strict_application_request=True,
        sandbox_binding=RuntimeSandboxBinding(
            enabled=False,
            backend="auto",
            network=False,
            environment=contract,
        ),
    )

    async def scenario() -> None:
        instance = await provisioner.create(EnvironmentCreateRequest(
            contract=contract,
            task_id="task-1",
        ))
        result = await runtime.run_once(
            "update app",
            application_request=ApplicationRequestFactory.from_input_source(
                "sdk", goal="update app"),
            environment=instance,
        )
        assert result == "done"
        assert (source / "app.py").read_text(encoding="utf-8") == "value = 1\n"
        assert (
            Path(instance.workspace_root) / "app.py"
        ).read_text(encoding="utf-8") == "value = 2\n"
        await runtime.close()

    asyncio.run(scenario())
