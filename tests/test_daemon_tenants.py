"""Tenant-scoped daemon control-plane authentication and tool policy."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.daemon.protocol import RPCError, RPCRequest
from krelcode.daemon.server import DaemonServer
from krelcode.daemon.tenants import (
    ROLE_MEMBER,
    ROLE_VIEWER,
    TenantStore,
    TenantToolPolicy,
)


def run(coro):
    return asyncio.run(coro)


def test_tenant_store_persists_policy_and_rejects_disabled_tokens(tmp_path: Path):
    store = TenantStore(tmp_path / "tenants.json")
    record, token = store.create("acme", role=ROLE_MEMBER)
    assert store.authenticate(token) == record
    assert store.authenticate("wrong") is None

    updated = store.set_policy(record.id, TenantToolPolicy(
        profile="team-delegation",
        allowlist=("read_*",),
    ))
    assert updated.policy.profile == "team-delegation"

    restored = TenantStore(tmp_path / "tenants.json")
    assert restored.get(record.id).policy.allowlist == ("read_*",)
    restored.disable(record.id)
    assert restored.authenticate(token) is None


def test_daemon_control_plane_creates_tenants_and_scopes_policy(tmp_path: Path):
    server = DaemonServer(tmp_path)

    async def scenario():
        created = await server.dispatch(
            RPCRequest.create("control.tenant.create", {
                "name": "alpha", "role": "member",
            }),
            tenant_id="", role="admin",
        )
        tenant_id = created["tenant"]["id"]
        token = created["token"]
        record = server.tenants.authenticate(token)
        assert record is not None and record.id == tenant_id

        own = await server.dispatch(
            RPCRequest.create("control.tools.policy.get", {}),
            tenant_id=tenant_id, role=ROLE_MEMBER,
        )
        assert own["policy"]["profile"] == "team"

        updated = await server.dispatch(
            RPCRequest.create("control.tools.policy.set", {
                "policy": {"profile": "team-research", "packs": ["web-browser"]},
            }),
            tenant_id=tenant_id, role=ROLE_MEMBER,
        )
        assert updated["policy"]["profile"] == "team-research"

        with pytest.raises(RPCError, match="instance admin"):
            await server.dispatch(
                RPCRequest.create("control.tenant.create", {"name": "other"}),
                tenant_id=tenant_id, role="admin",
            )

        with pytest.raises(RPCError, match="权限不足"):
            await server.dispatch(
                RPCRequest.create("control.tools.policy.set", {
                    "policy": {"profile": "full"},
                }),
                tenant_id=tenant_id, role=ROLE_VIEWER,
            )

        with pytest.raises(RPCError, match="其他 tenant"):
            await server.dispatch(
                RPCRequest.create("control.tools.policy.get", {
                    "tenant_id": "tenant-other",
                }),
                tenant_id=tenant_id, role=ROLE_MEMBER,
            )

    run(scenario())


def test_tenant_token_rotation_and_control_audit(tmp_path: Path):
    server = DaemonServer(tmp_path)

    async def scenario():
        created = await server.dispatch(
            RPCRequest.create("control.tenant.create", {"name": "rotate-me"}),
            tenant_id="", role="admin",
        )
        tenant_id = created["tenant"]["id"]
        old_token = created["token"]
        assert server.tenants.authenticate(old_token) is not None

        rotated = await server.dispatch(
            RPCRequest.create("control.tenant.rotate", {
                "tenant_id": tenant_id,
            }),
            tenant_id="", role="admin",
        )
        assert server.tenants.authenticate(old_token) is None
        assert server.tenants.authenticate(rotated["token"]) is not None

        audit = await server.dispatch(
            RPCRequest.create("control.tenant.audit", {}),
            tenant_id="", role="admin",
        )
        actions = [item["action"] for item in audit["audit"]]
        assert "tenant.create" in actions
        assert "tenant.rotate" in actions

    run(scenario())


def test_tenant_policy_is_injected_into_runtime_request(tmp_path: Path):
    from types import SimpleNamespace

    from krelcode.core.events import EventBus
    from krelcode.daemon.server_runtime import DaemonAgentRuntime
    from krelcode.daemon.tenants import TenantToolPolicy

    captured = []

    class Factory:
        async def __call__(self, request):
            captured.append(request)
            return DaemonAgentRuntime(
                task_runtime=SimpleNamespace(),
                resources=SimpleNamespace(register=lambda _resource: None),
                bus=EventBus(),
                agents=SimpleNamespace(
                    redactor=None,
                    sidechains=SimpleNamespace(redactor=None),
                    _handles={},
                ),
            )

    server = DaemonServer(
        tmp_path, idle_timeout=0, no_sandbox=True,
        log=lambda _line: None, agent_runtime_factory=Factory())
    record, _token = server.tenants.create(
        "policy-tenant", sandbox_backend="bubblewrap", sandbox_network=True)
    server.tenants.set_policy(record.id, TenantToolPolicy(
        profile="team-research",
        packs=("web-browser",),
        allowlist=("read_*", "web_*"),
    ))

    async def scenario():
        await server.agent_service._ensure_runtime(record.id)

    asyncio.run(scenario())
    assert captured
    request = captured[0]
    assert request.tenant_id == record.id
    assert request.config["tools"]["profile"] == "team-research"
    assert request.config["tools"]["packs"] == ["web-browser"]
    assert request.config["tools"]["allowlist"] == ["read_*", "web_*"]
    assert Path(request.workspace_root).is_dir()
    assert Path(request.workspace_root) != tmp_path
    assert record.id in str(request.workspace_root)
    assert request.credential_prefix.startswith("KRELCODE_TENANT_")
    assert request.sandbox_backend == "bubblewrap"
    assert request.sandbox_network is True
    assert request.trust_store_path.endswith("tool-definitions.json")
    assert record.id in request.trust_store_path


def test_daemon_tenant_catalog_snapshot_and_trust(tmp_path: Path):
    from types import SimpleNamespace

    from krelcode.core.events import EventBus
    from krelcode.daemon.server_runtime import DaemonAgentRuntime
    from krelcode.safety.tool_definition_trust import ToolDefinitionTrustStore
    from krelcode.tools.builtin.read_file import ReadFileTool
    from krelcode.tools.registry import ToolRegistry

    trust = ToolDefinitionTrustStore(tmp_path / "trust.json")
    registry = ToolRegistry([ReadFileTool()])

    class Factory:
        async def __call__(self, request):
            return DaemonAgentRuntime(
                task_runtime=SimpleNamespace(),
                resources=SimpleNamespace(register=lambda _resource: None),
                bus=EventBus(),
                agents=SimpleNamespace(
                    redactor=None,
                    sidechains=SimpleNamespace(redactor=None),
                    _handles={},
                ),
                loop=SimpleNamespace(),
                tool_registry=registry,
                tool_definition_trust=trust,
            )

    server = DaemonServer(
        tmp_path, idle_timeout=0, no_sandbox=True,
        log=lambda _line: None, agent_runtime_factory=Factory())
    record, _token = server.tenants.create("catalog-tenant")

    async def scenario():
        snapshot = await server.dispatch(
            RPCRequest.create("control.tools.snapshot", {}),
            tenant_id=record.id, role="member",
        )
        assert snapshot["catalog_version"]
        assert snapshot["tools"][0]["name"] == "read_file"
        assert snapshot["tools"][0]["trust_status"] == "new"

        trusted = await server.dispatch(
            RPCRequest.create("control.tools.trust", {
                "name": "read_file",
            }),
            tenant_id=record.id, role="member",
        )
        assert trusted["changed"] is True
        assert trusted["trust_status"] == "trusted"

    asyncio.run(scenario())


def test_tenant_jobs_are_isolated_from_daemon_jobs(tmp_path: Path):
    server = DaemonServer(
        tmp_path, idle_timeout=0, no_sandbox=True, log=lambda _line: None)
    record, _token = server.tenants.create("jobs-tenant")

    async def scenario():
        started = await server.dispatch(
            RPCRequest.create("job.start", {
                "command": "printf tenant-job",
            }),
            tenant_id=record.id, role="member",
        )
        assert started["job_id"]
        listed = await server.dispatch(
            RPCRequest.create("job.list", {}),
            tenant_id=record.id, role="member",
        )
        assert [item["job_id"] for item in listed] == [started["job_id"]]
        assert listed[0]["cwd"].startswith(record.workspace_root)
        assert server.jobs.list_jobs() == []
        _manager, store, bus = server._tenant_jobs[record.id]
        assert store.list()
        await _manager.shutdown()

    asyncio.run(scenario())


def test_legacy_tenant_records_get_credential_prefix(tmp_path: Path):
    path = tmp_path / "tenants.json"
    path.write_text(
        '{"schema_version":1,"tenants":[{"id":"tenant-old","name":"old",'
        '"token_hash":"x","role":"member","enabled":true,"created_at":1}]}',
        encoding="utf-8",
    )
    store = TenantStore(path)
    record = store.get("tenant-old")
    assert record is not None
    assert record.credential_prefix == "KRELCODE_TENANT_TENANT-OLD_"


def test_tenant_agent_records_do_not_leak_between_tenants(tmp_path: Path):
    server = DaemonServer(tmp_path, idle_timeout=0, log=lambda _line: None)
    alpha, _ = server.tenants.create("alpha")
    beta, _ = server.tenants.create("beta")
    server._tenant_agent_store(alpha.id).upsert("agent-a", {"status": "completed"})
    server._tenant_agent_store(beta.id).upsert("agent-b", {"status": "completed"})

    async def scenario():
        alpha_list = await server.dispatch(
            RPCRequest.create("agent.list", {}),
            tenant_id=alpha.id, role="member",
        )
        beta_list = await server.dispatch(
            RPCRequest.create("agent.list", {}),
            tenant_id=beta.id, role="member",
        )
        assert [item["agent_id"] for item in alpha_list] == ["agent-a"]
        assert [item["agent_id"] for item in beta_list] == ["agent-b"]

    asyncio.run(scenario())


def test_control_audit_is_append_only_exportable(tmp_path: Path):
    store = TenantStore(tmp_path / "tenants.json")
    record, _ = store.create("audit-tenant")
    store.set_policy(record.id, TenantToolPolicy(profile="team-research"))
    assert store.audit_log_path.is_file()
    assert store.audit(limit=10)[0]["action"] == "tenant.policy.set"

    export = tmp_path / "audit-export.jsonl"
    count = store.export_audit(export)
    assert count >= 2
    assert export.read_text(encoding="utf-8").count("\n") == count
