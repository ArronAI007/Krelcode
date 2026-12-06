"""Multi-tenant WebUI tenant selector and server-side token store."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.daemon.control_directory import (
    TenantControlDirectory,
    TenantTokenStore,
)


class FakeAdmin:
    def __init__(self):
        self.calls = []

    def control_request_sync(self, operation, params=None, *, timeout=30.0):
        self.calls.append((operation, dict(params or {})))
        if operation == "tenant.list":
            return {"tenants": [
                {"id": "tenant-a", "name": "Alpha"},
                {"id": "tenant-b", "name": "Beta"},
            ]}
        if operation == "tenant.create":
            return {
                "tenant": {"id": "tenant-c", "name": params["name"]},
                "token": "token-c",
            }
        if operation == "tenant.rotate":
            return {"tenant": {"id": params["tenant_id"]}, "token": "token-new"}
        raise AssertionError(operation)


def test_directory_lists_and_selects_tenants(tmp_path: Path):
    tokens = TenantTokenStore(tmp_path / "tokens.json")
    tokens.set("tenant-a", "token-a")
    admin = FakeAdmin()
    directory = TenantControlDirectory(
        tmp_path, token_path=tmp_path / "tokens.json", admin_client=admin)

    rows = directory.list_tenants()
    assert [item["id"] for item in rows] == ["tenant-a", "tenant-b"]
    assert rows[0]["has_token"] is True
    assert directory.default_tenant() == "tenant-a"
    assert directory.control("tenant-a") is not None
    assert directory.control("tenant-b") is None


def test_directory_create_and_rotate_persist_tokens(tmp_path: Path):
    token_path = tmp_path / "tokens.json"
    admin = FakeAdmin()
    directory = TenantControlDirectory(
        tmp_path, token_path=token_path, admin_client=admin)

    created = directory.create("Gamma")
    assert created["token"] == "token-c"
    assert TenantTokenStore(token_path).get("tenant-c") == "token-c"
    rotated = directory.rotate("tenant-c")
    assert rotated["token"] == "token-new"
    assert TenantTokenStore(token_path).get("tenant-c") == "token-new"
    assert json.loads(token_path.read_text())["tokens"]["tenant-c"] == "token-new"


def test_directory_audit_uses_admin_control_api(tmp_path: Path):
    class Admin(FakeAdmin):
        def control_request_sync(self, operation, params=None, *, timeout=30.0):
            if operation == "tenant.audit":
                return {"audit": [{"action": "tenant.create", "tenant_id": "a"}]}
            return super().control_request_sync(operation, params, timeout=timeout)

    directory = TenantControlDirectory(
        tmp_path, admin_client=Admin(), token_path=tmp_path / "tokens.json")
    assert directory.audit()[0]["action"] == "tenant.create"
