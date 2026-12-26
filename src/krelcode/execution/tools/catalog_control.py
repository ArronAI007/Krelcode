"""Content-light local control plane for the tool catalogue.

This module is deliberately not registered as a model tool. It exposes the
operations a local host needs: inspect catalog version/fingerprints, read trust
status, manage the local allowlist, and approve or revoke a tool definition.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Optional

from krelcode.contracts.tool import ToolDescriptor
from krelcode.contracts.tool_definition_trust import ToolDefinitionTrustStatus, tool_definition_identity
from krelcode.execution.safety.tool_definition_trust import ToolDefinitionTrustStore
from .registry import ToolRegistry


@dataclass(frozen=True)
class ToolCatalogPolicy:
    """Persisted local policy; intentionally separate from model tools."""

    profile: str = "standard"
    packs: tuple[str, ...] = ()
    allowlist: tuple[str, ...] = ()
    denylist: tuple[str, ...] = ()
    updated_at: float = 0.0

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "profile": self.profile,
            "packs": list(self.packs),
            "allowlist": list(self.allowlist),
            "denylist": list(self.denylist),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: object) -> "ToolCatalogPolicy":
        if not isinstance(raw, dict):
            return cls()
        return cls(
            profile=str(raw.get("profile") or "standard"),
            packs=tuple(str(item) for item in raw.get("packs") or ()),
            allowlist=tuple(str(item) for item in raw.get("allowlist") or ()),
            denylist=tuple(str(item) for item in raw.get("denylist") or ()),
            updated_at=float(raw.get("updated_at") or 0.0),
        )


class ToolCatalogPolicyStore:
    """Atomic, tolerant JSON persistence for a local catalog policy."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def load(self) -> ToolCatalogPolicy:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return ToolCatalogPolicy()
        return ToolCatalogPolicy.from_dict(raw)

    def save(self, policy: ToolCatalogPolicy) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            policy.as_dict(), ensure_ascii=False, indent=2) + "\n"
        fd, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass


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
    """Local catalog operations; never exposed through ToolRegistry."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        trust_store: Optional[ToolDefinitionTrustStore] = None,
        profile: str = "standard",
        packs: Iterable[str] = (),
        allowlist: Iterable[str] = (),
        denylist: Iterable[str] = (),
        loaded_tools: Iterable[str] = (),
        policy_path: Path | str | None = None,
    ) -> None:
        self.registry = registry
        self.trust_store = trust_store
        self._policy_store = (
            ToolCatalogPolicyStore(policy_path)
            if policy_path is not None else None
        )
        persisted = (
            self._policy_store.load() if self._policy_store is not None
            else None
        )
        if persisted is not None and persisted.updated_at:
            profile = persisted.profile
            packs = persisted.packs
            allowlist = persisted.allowlist
            denylist = persisted.denylist
        self.profile = str(profile or "standard")
        self.packs = tuple(str(item) for item in packs if str(item))
        self.allowlist = tuple(str(item) for item in allowlist if str(item))
        self.denylist = tuple(str(item) for item in denylist if str(item))
        self.loaded_tools = tuple(str(item) for item in loaded_tools if str(item))
        self._trusted: dict[str, str] = {}

    def snapshot_dict(self) -> dict[str, object]:
        return self.snapshot().as_dict()

    def policy_dict(self) -> dict[str, object]:
        return ToolCatalogPolicy(
            profile=self.profile,
            packs=self.packs,
            allowlist=self.allowlist,
            denylist=self.denylist,
        ).as_dict()

    def update_policy(self, values: object) -> dict[str, object]:
        if not isinstance(values, Mapping):
            raise ValueError("tool policy must be an object")
        policy = ToolCatalogPolicy.from_dict(dict(values))
        self.profile = policy.profile
        self.packs = policy.packs
        self.allowlist = policy.allowlist
        self.denylist = policy.denylist
        self._persist()
        return self.policy_dict()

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
        self.profile = str(profile or "standard")
        self.packs = tuple(str(item) for item in packs if str(item))
        self._persist()

    def set_allowlist(self, names: Iterable[str]) -> None:
        self.allowlist = tuple(str(item) for item in names if str(item))
        self._persist()

    def set_denylist(self, names: Iterable[str]) -> None:
        self.denylist = tuple(str(item) for item in names if str(item))
        self._persist()

    def _persist(self) -> None:
        if self._policy_store is None:
            return
        self._policy_store.save(ToolCatalogPolicy(
            profile=self.profile,
            packs=self.packs,
            allowlist=self.allowlist,
            denylist=self.denylist,
            updated_at=time.time(),
        ))

    def trust(self, name: str, *, approved_by: str = "local-control-plane") -> bool:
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
    "ToolCatalogPolicy",
    "ToolCatalogPolicyStore",
    "ToolCatalogSnapshot",
]
