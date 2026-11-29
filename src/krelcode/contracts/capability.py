"""Unified, read-only capability catalogue contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence


class CapabilityKind(str, Enum):
    TOOL = "tool"
    MCP_SERVER = "mcp_server"
    SKILL = "skill"
    AGENT_DEFINITION = "agent_definition"
    REMOTE_AGENT = "remote_agent"


class CapabilityHealth(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class CapabilityDescriptor:
    """Metadata needed to select, audit and explain one capability."""

    capability_id: str
    kind: CapabilityKind | str
    name: str = ""
    version: str = "1"
    owner: str = ""
    scope: str = "global"
    description: str = ""
    gateway_layer: str = ""
    health: CapabilityHealth | str = CapabilityHealth.UNKNOWN
    auth_mode: str = ""
    dependencies: tuple[str, ...] = ()
    provenance: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        capability_id = str(self.capability_id or "").strip()
        if not capability_id:
            raise ValueError("CapabilityDescriptor.capability_id 不能为空")
        object.__setattr__(self, "capability_id", capability_id)
        object.__setattr__(self, "kind", CapabilityKind(self.kind))
        object.__setattr__(self, "name", str(self.name or capability_id).strip())
        object.__setattr__(self, "version", str(self.version or "1").strip())
        object.__setattr__(self, "owner", str(self.owner or "").strip())
        object.__setattr__(self, "scope", str(self.scope or "global").strip())
        object.__setattr__(
            self, "description", str(self.description or "").strip())
        object.__setattr__(
            self, "gateway_layer", str(self.gateway_layer or "").strip())
        object.__setattr__(self, "health", CapabilityHealth(self.health))
        object.__setattr__(self, "auth_mode", str(self.auth_mode or "").strip())
        object.__setattr__(
            self,
            "dependencies",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.dependencies
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "provenance", str(self.provenance or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def key(self) -> tuple[CapabilityKind, str]:
        return CapabilityKind(self.kind), self.capability_id

    def to_dict(self) -> dict[str, object]:
        return {
            "capability_id": self.capability_id,
            "kind": CapabilityKind(self.kind).value,
            "name": self.name,
            "version": self.version,
            "owner": self.owner,
            "scope": self.scope,
            "description": self.description,
            "gateway_layer": self.gateway_layer,
            "health": CapabilityHealth(self.health).value,
            "auth_mode": self.auth_mode,
            "dependencies": list(self.dependencies),
            "provenance": self.provenance,
            "metadata": dict(self.metadata),
        }


class CapabilityRegistryPort(Protocol):
    def snapshot(self) -> tuple[CapabilityDescriptor, ...]: ...

    def get(
        self,
        capability_id: str,
        *,
        kind: CapabilityKind | str | None = None,
    ) -> CapabilityDescriptor | None: ...

    def search(
        self,
        query: str,
        *,
        kind: CapabilityKind | str | None = None,
        limit: int = 20,
    ) -> tuple[CapabilityDescriptor, ...]: ...


def capability_sort_key(
    descriptor: CapabilityDescriptor,
) -> tuple[str, str, str]:
    return (
        CapabilityKind(descriptor.kind).value,
        descriptor.name.casefold(),
        descriptor.capability_id,
    )


def dedupe_capabilities(
    descriptors: Sequence[CapabilityDescriptor],
) -> tuple[CapabilityDescriptor, ...]:
    values: dict[tuple[CapabilityKind, str], CapabilityDescriptor] = {}
    for descriptor in descriptors:
        values[descriptor.key] = descriptor
    return tuple(sorted(values.values(), key=capability_sort_key))


__all__ = [
    "CapabilityDescriptor",
    "CapabilityHealth",
    "CapabilityKind",
    "CapabilityRegistryPort",
    "capability_sort_key",
    "dedupe_capabilities",
]
