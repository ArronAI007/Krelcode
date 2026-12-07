"""Transport-neutral local tool-catalogue control plane port."""

from __future__ import annotations

from typing import Mapping, Protocol


class ToolCatalogControlPort(Protocol):
    """Operations exposed by the local control plane to adapters/UI."""

    def snapshot_dict(self) -> Mapping[str, object]: ...

    def policy_dict(self) -> Mapping[str, object]: ...

    def update_policy(self, values: Mapping[str, object]) -> Mapping[str, object]: ...

    def trust(self, name: str, *, approved_by: str = "webui") -> bool: ...

    def revoke(self, name: str) -> bool: ...


__all__ = ["ToolCatalogControlPort"]
