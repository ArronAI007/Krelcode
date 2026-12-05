"""Content-light team control plane for the tool catalogue.

This module is deliberately not registered as a model tool. It exposes the
operations a team host needs: inspect catalog version/fingerprints, read trust
status, manage the team allowlist, and approve or revoke a tool definition.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

from ..contracts.tool import ToolDescriptor
from ..contracts.tool_definition_trust import ToolDefinitionTrustStatus
from ..safety.tool_definition_trust import (
    ToolDefinitionTrustStore,
    tool_definition_identity,
)
from .registry import ToolRegistry


@dataclass(frozen=True)
class CatalogToolRecord:
    name: str
    source: str
    version: str
    fingerprint: str
    read_only: bool
    tier: str
    trust_status: str
    trusted: bool


@dataclass(frozen=True)
class ToolCatalogSnapshot:
    profile: str
    packs: tuple[str, ...]
    allowlist: tuple[str, ...]
    denylist: tuple[str, ...]
    catalog_version: str
    catalog_digest: str
    tools: tuple[CatalogToolRecord, ...]
    loaded_tools: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, object]:
        return {
            "profile": self.profile,
            "packs": list(self.packs),
            "allowlist": list(self.allowlist),
            "denylist": list(self.denylist),
            "catalog_version": self.catalog_version,
            "catalog_digest": self.catalog_digest,
            "loaded_tools": list(self.loaded_tools),
            "tools": [
                {
                    "name": item.name,
                    "source": item.source,
                    "version": item.version,
                    "fingerprint": item.fingerprint,
                    "read_only": item.read_only,
                    "tier": item.tier,
                    "trust_status": item.trust_status,
                    "trusted": item.trusted,
                }
                for item in self.tools
            ],
        }


class ToolCatalogControlPlane:
    """Team-facing catalog operations; never exposed through ToolRegistry."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        trust_store: Optional[ToolDefinitionTrustStore] = None,
        profile: str = "team",
        packs: Iterable[str] = (),
        allowlist: Iterable[str] = (),
        denylist: Iterable[str] = (),
        loaded_tools: Iterable[str] = (),
    ) -> None:
        self.registry = registry
        self.trust_store = trust_store
        self.profile = str(profile or "team")
        self.packs = tuple(str(item) for item in packs if str(item))
        self.allowlist = tuple(str(item) for item in allowlist if str(item))
        self.denylist = tuple(str(item) for item in denylist if str(item))
        self.loaded_tools = tuple(str(item) for item in loaded_tools if str(item))
        self._trusted: dict[str, str] = {}

    def snapshot(self) -> ToolCatalogSnapshot:
        records: list[CatalogToolRecord] = []
        for name in self.registry.names():
            descriptor = self.registry.descriptor(name)
            prompt = self.registry.prompt_spec(name)
            if descriptor is None or prompt is None:
                continue
            identity = tool_definition_identity(descriptor, prompt)
            status = self._status(identity.key)
            records.append(CatalogToolRecord(
                name=name,
                source=descriptor.source.value,
                version=descriptor.version,
                fingerprint=identity.fingerprint,
                read_only=descriptor.read_only,
                tier=str(getattr(descriptor.tier, "value", descriptor.tier)),
                trust_status=status.value,
                trusted=status is ToolDefinitionTrustStatus.TRUSTED,
            ))
        digest = self.registry.catalog_digest()
        return ToolCatalogSnapshot(
            profile=self.profile,
            packs=self.packs,
            allowlist=self.allowlist,
            denylist=self.denylist,
            catalog_version=digest[:12],
            catalog_digest=digest,
            tools=tuple(records),
            loaded_tools=self.loaded_tools,
        )

    def set_profile(self, profile: str, packs: Iterable[str] = ()) -> None:
        self.profile = str(profile or "team")
        self.packs = tuple(str(item) for item in packs if str(item))

    def set_allowlist(self, names: Iterable[str]) -> None:
        self.allowlist = tuple(str(item) for item in names if str(item))

    def set_denylist(self, names: Iterable[str]) -> None:
        self.denylist = tuple(str(item) for item in names if str(item))

    def trust(self, name: str, *, approved_by: str = "team-control-plane") -> bool:
        descriptor, prompt = self._identity_parts(name)
        if descriptor is None or prompt is None or self.trust_store is None:
            return False
        identity = tool_definition_identity(descriptor, prompt)
        self.trust_store.approve(
            identity,
            approved_by=approved_by,
            metadata={"source": "tool-catalog-control-plane"},
        )
        self._trusted[identity.key] = ToolDefinitionTrustStatus.TRUSTED.value
        return True

    def revoke(self, name: str) -> bool:
        descriptor, prompt = self._identity_parts(name)
        if descriptor is None or prompt is None or self.trust_store is None:
            return False
        identity = tool_definition_identity(descriptor, prompt)
        revoked = self.trust_store.revoke(identity)
        if revoked:
            self._trusted[identity.key] = ToolDefinitionTrustStatus.REVOKED.value
        return revoked

    def _identity_parts(
        self, name: str,
    ) -> tuple[Optional[ToolDescriptor], object | None]:
        return self.registry.descriptor(name), self.registry.prompt_spec(name)

    def _status(self, key: str) -> ToolDefinitionTrustStatus:
        cached = self._trusted.get(key)
        if cached:
            return ToolDefinitionTrustStatus(cached)
        store = self.trust_store
        if store is None:
            return ToolDefinitionTrustStatus.TRUSTED
        for record in store.records():
            if record.identity.key == key:
                if record.revoked:
                    return ToolDefinitionTrustStatus.REVOKED
                return ToolDefinitionTrustStatus.TRUSTED
        return ToolDefinitionTrustStatus.NEW


__all__ = [
    "CatalogToolRecord",
    "ToolCatalogControlPlane",
    "ToolCatalogSnapshot",
]
