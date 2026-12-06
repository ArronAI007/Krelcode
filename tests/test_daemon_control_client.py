"""Web control port adapter routes to one tenant daemon token."""

from __future__ import annotations

from pathlib import Path

from krelcode.daemon.control_client import DaemonToolControlClient


class FakeClient:
    def __init__(self):
        self.calls = []

    def control_request_sync(self, operation, params=None, *, timeout=30.0):
        self.calls.append((operation, dict(params or {})))
        if operation == "tools.snapshot":
            return {"tenant_id": "tenant-a", "tools": []}
        if operation == "tools.policy.get":
            return {"profile": "team"}
        if operation == "tools.policy.set":
            return {"profile": params["policy"]["profile"]}
        if operation == "tools.trust":
            return {"changed": True}
        if operation == "tools.revoke":
            return {"changed": False}
        raise AssertionError(operation)


def test_control_client_maps_tenant_rpc_operations(tmp_path: Path):
    fake = FakeClient()
    control = DaemonToolControlClient(tmp_path, "tenant-token", client=fake)

    assert control.snapshot_dict()["tenant_id"] == "tenant-a"
    assert control.policy_dict()["profile"] == "team"
    assert control.update_policy({"profile": "team-research"})["profile"] == "team-research"
    assert control.trust("read_file") is True
    assert control.revoke("read_file") is False
    assert [item[0] for item in fake.calls] == [
        "tools.snapshot",
        "tools.policy.get",
        "tools.policy.set",
        "tools.trust",
        "tools.revoke",
    ]
