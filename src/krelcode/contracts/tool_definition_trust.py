"""Tool definition identity, drift and reauthorization contracts."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol

from .tool import SideEffectKind, ToolDescriptor


def _text(value: object) -> str:
    return str(value or "").strip()


class ToolDefinitionTrustStatus(str, Enum):
    BASELINE = "baseline"
    TRUSTED = "trusted"
    CHANGED = "changed"
    NEW = "new"
    REVOKED = "revoked"


@dataclass(frozen=True)
class ToolDefinitionIdentity:
    name: str
    source: str
    provider: str
    fingerprint: str
    version: str = ""
    implementation_digest: str = ""
    side_effect: str = "none"
    read_only: bool = False

    def __post_init__(self) -> None:
        for name in (
            "name", "source", "provider", "fingerprint", "version",
            "implementation_digest", "side_effect",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.name or not self.fingerprint:
            raise ValueError("ToolDefinitionIdentity 缺少 name/fingerprint")

    @property
    def key(self) -> str:
        return f"{self.source}:{self.provider}:{self.name}".lower()

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "source": self.source,
            "provider": self.provider,
            "fingerprint": self.fingerprint,
            "version": self.version,
            "implementation_digest": self.implementation_digest,
            "side_effect": self.side_effect,
            "read_only": self.read_only,
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "ToolDefinitionIdentity":
        return cls(
            name=str(raw.get("name") or ""),
            source=str(raw.get("source") or ""),
            provider=str(raw.get("provider") or ""),
            fingerprint=str(raw.get("fingerprint") or ""),
            version=str(raw.get("version") or ""),
            implementation_digest=str(
                raw.get("implementation_digest") or ""),
            side_effect=str(raw.get("side_effect") or "none"),
            read_only=bool(raw.get("read_only", False)),
        )


@dataclass(frozen=True)
class ToolDefinitionTrustDecision:
    identity: ToolDefinitionIdentity
    status: ToolDefinitionTrustStatus | str
    requires_reauthorization: bool = False
    approved_fingerprint: str = ""
    reason: str = ""
    approved_at: float = 0.0
    approved_by: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "status", ToolDefinitionTrustStatus(self.status))
        object.__setattr__(
            self, "requires_reauthorization",
            bool(self.requires_reauthorization))
        object.__setattr__(
            self, "approved_fingerprint",
            _text(self.approved_fingerprint))
        object.__setattr__(self, "reason", _text(self.reason))
        object.__setattr__(
            self, "approved_at", max(0.0, float(self.approved_at)))
        object.__setattr__(
            self, "approved_by", _text(self.approved_by))

    def to_dict(self) -> dict[str, object]:
        return {
            "identity": self.identity.to_dict(),
            "status": ToolDefinitionTrustStatus(self.status).value,
            "requires_reauthorization": self.requires_reauthorization,
            "approved_fingerprint": self.approved_fingerprint,
            "reason": self.reason,
            "approved_at": self.approved_at,
            "approved_by": self.approved_by,
        }


@dataclass(frozen=True)
class ToolDefinitionTrustRecord:
    identity: ToolDefinitionIdentity
    approved_at: float = field(default_factory=time.time)
    approved_by: str = "trust-on-first-use"
    revoked: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "approved_at", max(0.0, float(self.approved_at)))
        object.__setattr__(
            self, "approved_by", _text(self.approved_by))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "identity": self.identity.to_dict(),
            "approved_at": self.approved_at,
            "approved_by": self.approved_by,
            "revoked": self.revoked,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "ToolDefinitionTrustRecord":
        identity = raw.get("identity")
        metadata = raw.get("metadata")
        return cls(
            identity=ToolDefinitionIdentity.from_dict(
                identity if isinstance(identity, Mapping) else {}),
            approved_at=float(str(raw.get("approved_at") or 0.0)),
            approved_by=str(raw.get("approved_by") or ""),
            revoked=bool(raw.get("revoked", False)),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


def tool_definition_identity(
    descriptor: ToolDescriptor,
    prompt_spec: object | None = None,
) -> ToolDefinitionIdentity:
    payload = {
        "name": descriptor.name if hasattr(descriptor, "name") else "",
        "source": descriptor.source.value,
        "mcp_server": descriptor.mcp_server or "",
        "plugin_name": descriptor.plugin_name or "",
        "version": descriptor.version,
        "execution_runtime": descriptor.resolved_execution_runtime.value,
        "read_only": descriptor.read_only,
        "input_schema": _mapping(getattr(prompt_spec, "parameters", {})),
        "output_schema": dict(descriptor.output_schema),
        "description": str(getattr(prompt_spec, "description", "") or ""),
        "instructions": str(getattr(prompt_spec, "instructions", "") or ""),
        "when_to_use": _sequence(getattr(prompt_spec, "when_to_use", ())),
        "when_not_to_use": _sequence(
            getattr(prompt_spec, "when_not_to_use", ())),
        "side_effect": _side_effect_payload(descriptor),
        "metadata": dict(descriptor.metadata),
        "implementation_digest": descriptor.implementation_digest,
    }
    fingerprint = hashlib.sha256(
        _canonical(payload).encode("utf-8")
    ).hexdigest()
    name = str(
        getattr(prompt_spec, "name", "")
        or getattr(descriptor, "name", "")
        or _mapping(descriptor.metadata).get("tool_name", "")
    ).strip()
    if not name:
        name = str(descriptor.metadata.get("name") or "unnamed")
    provider = descriptor.mcp_server or descriptor.plugin_name or (
        descriptor.source.value)
    return ToolDefinitionIdentity(
        name=name,
        source=descriptor.source.value,
        provider=provider,
        fingerprint=fingerprint,
        version=descriptor.version,
        implementation_digest=descriptor.implementation_digest,
        side_effect=SideEffectKind(descriptor.side_effect.kind).value,
        read_only=descriptor.read_only,
    )


def _side_effect_payload(descriptor: ToolDescriptor) -> dict[str, object]:
    value = descriptor.side_effect
    return {
        "kind": SideEffectKind(value.kind).value,
        "replay_safe": value.replay_safe,
        "idempotent": value.idempotent,
        "preflight_check": value.preflight_check,
        "compensation": value.compensation,
        "metadata": dict(value.metadata),
    }


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


def _canonical(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )

class ToolDefinitionTrustStorePort(Protocol):
    """Port used by the agent loop for tool-definition drift checks."""

    def evaluate(
        self,
        identity: ToolDefinitionIdentity,
    ) -> ToolDefinitionTrustDecision: ...

    def approve(
        self,
        identity: ToolDefinitionIdentity,
        *,
        approved_by: str,
        metadata: Mapping[str, object] | None = None,
    ) -> ToolDefinitionTrustRecord: ...

    def revoke(self, identity: ToolDefinitionIdentity) -> bool: ...

    def records(self) -> tuple[ToolDefinitionTrustRecord, ...]: ...


__all__ = [
    "ToolDefinitionIdentity",
    "ToolDefinitionTrustDecision",
    "ToolDefinitionTrustRecord",
    "ToolDefinitionTrustStatus",
    "ToolDefinitionTrustStorePort",
    "tool_definition_identity",
]
