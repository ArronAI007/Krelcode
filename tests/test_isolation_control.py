"""Truthful isolation, capability grants, egress and MicroVM contracts."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.credentials import CredentialUseRequest
from krelcode.contracts.environment import (
    EnvironmentCapabilities,
    EnvironmentContract,
    EnvironmentIsolation,
    EnvironmentKind,
)
from krelcode.contracts.environment_models import (
    EnvironmentWorkspacePolicy,
    NetworkMode,
    NetworkPolicy,
    SecretReference,
)
from krelcode.contracts.credentials import CredentialBrokerPort
from krelcode.contracts.isolation import (
    IsolationBackendKind,
    IsolationBackendManifest,
    IsolationRuntimeProfile,
    RemoteMicroVMInstance,
    TaskCapabilityGrant,
)
from krelcode.scheduling.runtime.environment.conformance import EnvironmentContractConformance
from krelcode.scheduling.runtime.environment.isolation import isolation_manifest_for_capabilities, validate_capability_grant
from krelcode.scheduling.runtime.environment.isolation_conformance import IsolationConformanceSuite
from krelcode.scheduling.runtime.environment.microvm import RemoteMicroVMEnvironmentProvisioner
from krelcode.execution.safety.credentials import LocalCredentialBroker
from krelcode.execution.safety.egress import LocalEgressProxyBroker
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.execution.browser.tools import BrowserOpenTool
from krelcode.contracts.tool import RuntimeSnapshot, ToolContext
from krelcode.contracts.identity import RuntimeSandboxBinding
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.scheduling.runtime.execution import LocalTaskRuntime


def _caps(*, isolated: bool) -> EnvironmentCapabilities:
    return EnvironmentCapabilities(
        backend="container" if isolated else "static",
        kind=(
            EnvironmentKind.ISOLATED_WORKSPACE
            if isolated else EnvironmentKind.LOCAL_WORKSPACE
        ),
        isolation=(
            EnvironmentIsolation.CONTAINER
            if isolated else EnvironmentIsolation.STATIC
        ),
        filesystem_isolation=isolated,
        network_isolation=isolated,
        domain_egress_control=isolated,
        supports_isolated_workspace=isolated,
        supports_secret_broker=isolated,
        metadata={"secret_delivery_modes": ["env"]},
    )


def test_isolation_manifest_is_truthful_about_shared_kernel() -> None:
    static = isolation_manifest_for_capabilities(_caps(isolated=False))
    container = isolation_manifest_for_capabilities(_caps(isolated=True))

    assert static.backend is IsolationBackendKind.STATIC
    assert static.profile.shared_host_kernel is True
    assert container.backend is IsolationBackendKind.CONTAINER
    assert container.profile.pid_namespace is True
    assert container.profile.no_new_privileges is True
    assert static.digest != container.digest


def test_fail_closed_rejects_unenforced_network_contract() -> None:
    contract = EnvironmentContract(
        environment_id="fail-closed",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        network=NetworkPolicy(
            mode=NetworkMode.ALLOWLIST,
            allowed_domains=("example.com",),
            require_enforcement=False,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
        metadata={"fail_closed": True},
    )
    report = EnvironmentContractConformance().check(
        contract,
        _caps(isolated=False),
        fail_closed=True,
    )

    assert report.allowed is False
    assert any("Fail-closed" in item for item in report.errors)


def test_capability_grant_rejects_scope_expansion() -> None:
    contract = EnvironmentContract(
        environment_id="granted",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        network=NetworkPolicy(
            mode=NetworkMode.ALLOWLIST,
            allowed_domains=("example.com",),
            require_enforcement=True,
        ),
        secrets=(SecretReference(
            name="TOKEN",
            reference="vault:token",
        ),),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
    )
    manifest = isolation_manifest_for_capabilities(_caps(isolated=True))
    grant = TaskCapabilityGrant(
        grant_id="",
        task_id="task-1",
        network_domains=("other.example",),
        secret_names=("OTHER",),
        package_install=False,
        require_network_enforcement=True,
        require_domain_acl_enforcement=True,
        require_secret_isolation=True,
    )

    errors = validate_capability_grant(
        grant, contract, _caps(isolated=True), manifest)

    assert any("域名 Grant 超出" in item for item in errors)
    assert any("Secret Grant 超出" in item for item in errors)


def test_egress_proxy_enforces_domains_and_revokes_by_environment() -> None:
    broker = LocalEgressProxyBroker("http://egress.internal:8080")
    grant = broker.issue(
        task_id="task-1",
        tenant_id="tenant-1",
        environment_id="env-1",
        allowed_domains=("*.example.com",),
    )

    assert broker.authorize_url(
        grant.grant_id, "https://api.example.com/path").allowed
    assert not broker.authorize_url(
        grant.grant_id, "https://evil.test/path").allowed
    assert broker.revoke_environment("env-1") == (grant.grant_id,)
    assert not broker.authorize_url(
        grant.grant_id, "https://api.example.com/path").allowed


def test_credential_rebind_revokes_previous_environment_grants() -> None:
    broker = LocalCredentialBroker(
        lambda reference, request: "secret-value")

    async def scenario() -> None:
        reference = SecretReference(name="TOKEN", reference="vault:token")
        grant = await broker.issue(CredentialUseRequest(
            references=(reference,),
            actor_id="user-1",
            tenant_id="tenant-1",
            task_id="task-1",
            environment_id="env-old",
        ))
        assert broker.rebind_environment("env-old", "env-new") == (
            grant.grant_id,
        )
        assert await broker.revoke(grant.grant_id) is False

    asyncio.run(scenario())


def test_action_plane_rejects_commands_outside_grant(tmp_path: Path) -> None:
    sandbox = ExecutionSandbox(tmp_path, backend="static")
    grant = TaskCapabilityGrant(
        grant_id="",
        task_id="task-1",
        package_install=False,
        write_roots=(str(tmp_path),),
    )

    assert "Package Install" in (
        sandbox.audit_command(
            "pip install requests",
            tmp_path,
            capability_grant=grant,
        ) or ""
    )
    outside = tmp_path.parent
    assert "可写范围" in (
        sandbox.audit_command(
            "pwd",
            outside,
            capability_grant=grant,
        ) or ""
    )


def test_browser_open_requires_browser_and_domain_grant() -> None:
    class Runtime:
        async def open(self, *args, **kwargs):
            raise AssertionError("runtime must not be called")

    tool = BrowserOpenTool(Runtime())
    grant = TaskCapabilityGrant(
        grant_id="",
        task_id="task-1",
        browser=False,
    )
    ctx = ToolContext(
        workspace_root=Path("/tmp"),
        runtime=RuntimeSnapshot(capability_grant=grant),
    )
    result = asyncio.run(tool.execute(
        {"url": "https://example.com"},
        ctx,
    ))

    assert result.is_error
    assert "Browser" in result.content


def test_isolation_conformance_suite_emits_evidence_digest() -> None:
    manifest = IsolationBackendManifest(
        manifest_id="",
        backend=IsolationBackendKind.CONTAINER,
        implementation="test-container",
        profile=IsolationRuntimeProfile(
            shared_host_kernel=True,
            user_namespace=True,
            pid_namespace=True,
            network_enforcement="kernel_enforced",
            domain_enforcement="kernel_enforced",
        ),
    )
    result = IsolationConformanceSuite(
        cases=("host_filesystem_denied", "network_policy_enforced"),
    ).run(
        manifest,
        {
            "host_filesystem_denied": lambda: {
                "passed": True,
                "evidence": {"path": "/host"},
            },
            "network_policy_enforced": lambda: True,
        },
        required_cases=("host_filesystem_denied", "network_policy_enforced"),
    )

    assert result.passed
    assert result.digest
    assert all(item.passed for item in result.checks)


def test_remote_microvm_adapter_reports_true_isolation() -> None:
    class Remote:
        async def create(self, **kwargs):
            del kwargs
            return RemoteMicroVMInstance(
                instance_id="microvm-1",
                workspace_root="/remote/workspace",
                backend="firecracker",
            )

        async def terminate(self, instance_id: str) -> bool:
            return instance_id == "microvm-1"

    manifest = IsolationBackendManifest(
        manifest_id="",
        backend=IsolationBackendKind.FIRECRACKER,
        implementation="test-firecracker",
        profile=IsolationRuntimeProfile(
            shared_host_kernel=False,
            guest_kernel=True,
            network_enforcement="hypervisor_enforced",
            domain_enforcement="hypervisor_enforced",
            secret_isolation=True,
        ),
    )
    provisioner = RemoteMicroVMEnvironmentProvisioner(
        Remote(),
        manifest=manifest,
    )
    contract = EnvironmentContract(
        environment_id="microvm",
        kind=EnvironmentKind.MANAGED,
        network=NetworkPolicy(
            mode=NetworkMode.ALLOWLIST,
            allowed_domains=("example.com",),
            require_enforcement=True,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
    )

    async def scenario():
        from krelcode.contracts.environment import EnvironmentCreateRequest
        instance = await provisioner.create(EnvironmentCreateRequest(
            contract=contract,
            task_id="task-1",
            metadata={"tenant_id": "tenant-1"},
        ))
        assert instance.capabilities.isolation is EnvironmentIsolation.MICROVM
        assert await provisioner.dispose(instance.instance_id)

    asyncio.run(scenario())


def test_runtime_task_derives_capability_grant_from_contract() -> None:
    class Executor(RuntimeTaskExecutorPort):
        async def execute(self, task: RuntimeTask) -> str:
            return task.message

    contract = EnvironmentContract(
        environment_id="grant-task",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        network=NetworkPolicy(
            mode=NetworkMode.ALLOWLIST,
            allowed_domains=("example.com",),
            require_enforcement=True,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
    )

    async def scenario():
        runtime = LocalTaskRuntime()
        handle = runtime.submit(RuntimeTask(
            turn_id="grant",
            message="grant",
            application=ApplicationRequestFactory.from_input_source(
                "headless",
                goal="grant",
            ),
            sandbox=RuntimeSandboxBinding(environment=contract),
        ), Executor())
        state = runtime.inspect(handle.task_id)
        await handle.wait()
        return state

    state = asyncio.run(scenario())

    assert state.capability_grant is not None
    assert state.capability_grant.network_domains == ("example.com",)
    assert state.capability_grant.require_domain_acl_enforcement is True
