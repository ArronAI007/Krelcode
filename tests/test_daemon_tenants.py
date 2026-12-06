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
