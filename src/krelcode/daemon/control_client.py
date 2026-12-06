"""Synchronous adapter from the Web control port to a tenant daemon."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional, cast

from .client_transport import DaemonClient


class DaemonToolControlClient:
    """Implements ToolCatalogControlPort against one tenant token."""

    def __init__(
        self,
        workspace_root: Path,
        tenant_token: str,
        *,
        client: Optional[DaemonClient] = None,
    ) -> None:
        self.client = client or DaemonClient(
            Path(workspace_root), auth_token=tenant_token)

    def snapshot_dict(self) -> Mapping[str, object]:
        return cast(
            Mapping[str, object],
            self.client.control_request_sync("tools.snapshot"))

    def policy_dict(self) -> Mapping[str, object]:
        return cast(
            Mapping[str, object],
            self.client.control_request_sync("tools.policy.get"))

    def update_policy(
        self, values: Mapping[str, object],
    ) -> Mapping[str, object]:
        return cast(
            Mapping[str, object],
            self.client.control_request_sync(
                "tools.policy.set", {"policy": dict(values)}),
        )

    def trust(self, name: str, *, approved_by: str = "webui") -> bool:
        result = self.client.control_request_sync(
            "tools.trust", {"name": name, "approved_by": approved_by})
        return bool(result.get("changed", False))

    def revoke(self, name: str) -> bool:
        result = self.client.control_request_sync(
            "tools.revoke", {"name": name})
        return bool(result.get("changed", False))


__all__ = ["DaemonToolControlClient"]
