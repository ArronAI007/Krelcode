"""Identity, protocol and forwarding contracts for the MCP gateway."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class MCPProtocolGeneration(str, Enum):
    LEGACY = "legacy"
    MODERN = "modern"
    UNKNOWN = "unknown"


class MCPHealthLayerKind(str, Enum):
    CONNECTION = "connection"
    PROTOCOL = "protocol"
    AUTHENTICATION = "authentication"
    DEPENDENCY = "dependency"


class MCPHealthStatus(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


def _digest(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class CallerIdentity:
    principal_id: str = ""
    tenant_id: str = ""
    organization_id: str = ""
    auth_method: str = ""
    authenticated: bool = False
    claims_digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "principal_id",
            "tenant_id",
            "organization_id",
            "auth_method",
            "claims_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "authenticated", bool(self.authenticated))
        if self.authenticated and (
            not self.principal_id
            or not self.tenant_id
            or not self.auth_method
        ):
            raise ValueError(
                "已认证 CallerIdentity 需要 principal/tenant/auth_method")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def identity_digest(self) -> str:
        return _digest({
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "organization_id": self.organization_id,
            "auth_method": self.auth_method,
            "authenticated": self.authenticated,
            "claims_digest": self.claims_digest,
        })

    def to_dict(self) -> dict[str, object]:
        return {
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "organization_id": self.organization_id,
            "auth_method": self.auth_method,
            "authenticated": self.authenticated,
            "claims_digest": self.claims_digest,
            "identity_digest": self.identity_digest,
            "metadata": dict(self.metadata),
        }

    def audit_record(self) -> dict[str, object]:
        return {
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "organization_id": self.organization_id,
            "auth_method": self.auth_method,
            "authenticated": self.authenticated,
            "claims_digest": self.claims_digest,
            "identity_digest": self.identity_digest,
            "metadata_keys": sorted(self.metadata),
        }


@dataclass(frozen=True)
class MCPProtocolContext:
    generation: MCPProtocolGeneration | str
    protocol_version: str = ""
    transport: str = ""
    method: str = ""
    request_metadata: Mapping[str, object] = field(default_factory=dict)
    mirrored_name: str = ""
    capability_snapshot_id: str = ""
    metadata_digest: str = ""
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "generation", MCPProtocolGeneration(self.generation))
        for name in (
            "protocol_version",
            "transport",
            "method",
            "mirrored_name",
            "capability_snapshot_id",
            "metadata_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        request_metadata = dict(self.request_metadata)
        object.__setattr__(
            self, "request_metadata", MappingProxyType(request_metadata))
        if not self.metadata_digest:
            object.__setattr__(
                self, "metadata_digest", _digest(request_metadata))
        object.__setattr__(
            self,
            "limitations",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.limitations
                if str(item).strip()
            )),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "generation": MCPProtocolGeneration(self.generation).value,
            "protocol_version": self.protocol_version,
            "transport": self.transport,
            "method": self.method,
            "metadata_digest": self.metadata_digest,
            "mirrored_name": self.mirrored_name,
            "capability_snapshot_id": self.capability_snapshot_id,
            "limitations": list(self.limitations),
        }


@dataclass(frozen=True)
class MCPForwardingPlan:
    server: str
    method: str
    tool_name: str
    generation: MCPProtocolGeneration | str
    protocol_version: str = ""
    endpoint_id: str = ""
    mirrored_name: str = ""
    name_mirror_required: bool = False
    caller_identity_digest: str = ""
    protocol_context_digest: str = ""
    request_digest: str = ""
    headers_digest: str = ""
    body_digest: str = ""
    policy_version: str = ""
    validation_status: str = "not_applicable"

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "generation", MCPProtocolGeneration(self.generation))
        for name in (
            "server",
            "method",
            "tool_name",
            "protocol_version",
            "endpoint_id",
            "mirrored_name",
            "caller_identity_digest",
            "protocol_context_digest",
            "request_digest",
            "headers_digest",
            "body_digest",
            "policy_version",
            "validation_status",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "name_mirror_required",
            bool(self.name_mirror_required),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "server": self.server,
            "method": self.method,
            "tool_name": self.tool_name,
            "generation": MCPProtocolGeneration(self.generation).value,
            "protocol_version": self.protocol_version,
            "endpoint_id": self.endpoint_id,
            "mirrored_name": self.mirrored_name,
            "name_mirror_required": self.name_mirror_required,
            "caller_identity_digest": self.caller_identity_digest,
            "protocol_context_digest": self.protocol_context_digest,
            "request_digest": self.request_digest,
            "headers_digest": self.headers_digest,
            "body_digest": self.body_digest,
            "policy_version": self.policy_version,
            "validation_status": self.validation_status,
        }


@dataclass(frozen=True)
class MCPDiscoverySnapshot:
    server: str
    source: str
    generation: MCPProtocolGeneration | str
    protocol_version: str
    announced_versions: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    observed_at: float = field(default_factory=time.time)
    ttl_seconds: float = 300.0
    digest: str = ""

    def __post_init__(self) -> None:
        for name in ("server", "source", "protocol_version"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.server or not self.source:
            raise ValueError("MCPDiscoverySnapshot 需要 server/source")
        object.__setattr__(
            self, "generation", MCPProtocolGeneration(self.generation))
        object.__setattr__(
            self,
            "announced_versions",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.announced_versions
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "capabilities",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.capabilities
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        object.__setattr__(
            self, "ttl_seconds", max(0.0, float(self.ttl_seconds)))
        if not self.digest:
            object.__setattr__(self, "digest", _digest({
                "server": self.server,
                "source": self.source,
                "generation": MCPProtocolGeneration(self.generation).value,
                "protocol_version": self.protocol_version,
                "announced_versions": self.announced_versions,
                "capabilities": self.capabilities,
            }))

    @property
    def expires_at(self) -> float:
        return self.observed_at + self.ttl_seconds

    def is_fresh(self, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        return current <= self.expires_at

    def to_dict(self, *, now: float | None = None) -> dict[str, object]:
        return {
            "server": self.server,
            "source": self.source,
            "generation": MCPProtocolGeneration(self.generation).value,
            "protocol_version": self.protocol_version,
            "announced_versions": list(self.announced_versions),
            "capabilities": list(self.capabilities),
            "observed_at": self.observed_at,
            "ttl_seconds": self.ttl_seconds,
            "expires_at": self.expires_at,
            "fresh": self.is_fresh(now),
            "digest": self.digest,
        }


@dataclass(frozen=True)
class MCPHealthLayer:
    kind: MCPHealthLayerKind | str
    status: MCPHealthStatus | str
    detail: str = ""
    observed_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    evidence_digest: str = ""
    probe_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "kind", MCPHealthLayerKind(self.kind))
        object.__setattr__(
            self, "status", MCPHealthStatus(self.status))
        for name in ("detail", "evidence_digest", "probe_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))

    def is_fresh(self, now: float | None = None) -> bool:
        if self.expires_at <= 0:
            return True
        return (time.time() if now is None else float(now)) <= self.expires_at

    def to_dict(self, *, now: float | None = None) -> dict[str, object]:
        return {
            "kind": MCPHealthLayerKind(self.kind).value,
            "status": MCPHealthStatus(self.status).value,
            "detail": self.detail,
            "observed_at": self.observed_at,
            "expires_at": self.expires_at,
            "fresh": self.is_fresh(now),
            "evidence_digest": self.evidence_digest,
            "probe_id": self.probe_id,
        }


@dataclass(frozen=True)
class MCPHealthSnapshot:
    server: str
    layers: tuple[MCPHealthLayer, ...]
    aggregate_status: MCPHealthStatus | str
    observed_at: float = field(default_factory=time.time)
    digest: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "server", str(self.server or "").strip())
        if not self.server:
            raise ValueError("MCPHealthSnapshot.server 不能为空")
        object.__setattr__(self, "layers", tuple(self.layers))
        object.__setattr__(
            self,
            "aggregate_status",
            MCPHealthStatus(self.aggregate_status),
        )
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        if not self.digest:
            object.__setattr__(self, "digest", _digest({
                "server": self.server,
                "aggregate_status": MCPHealthStatus(
                    self.aggregate_status).value,
                "layers": [
                    item.to_dict(now=self.observed_at)
                    for item in self.layers
                ],
            }))

    def layer(self, kind: MCPHealthLayerKind | str) -> MCPHealthLayer | None:
        expected = MCPHealthLayerKind(kind)
        return next((
            item for item in self.layers if item.kind is expected
        ), None)

    def to_dict(self, *, now: float | None = None) -> dict[str, object]:
        return {
            "server": self.server,
            "aggregate_status": MCPHealthStatus(
                self.aggregate_status).value,
            "observed_at": self.observed_at,
            "digest": self.digest,
            "layers": [
                item.to_dict(now=now) for item in self.layers
            ],
        }


def aggregate_health_status(
    layers: tuple[MCPHealthLayer, ...],
) -> MCPHealthStatus:
    states = {MCPHealthStatus(item.status) for item in layers}
    if MCPHealthStatus.UNAVAILABLE in states:
        return MCPHealthStatus.UNAVAILABLE
    if MCPHealthStatus.UNKNOWN in states:
        return MCPHealthStatus.UNKNOWN
    if MCPHealthStatus.DEGRADED in states:
        return MCPHealthStatus.DEGRADED
    return MCPHealthStatus.HEALTHY


__all__ = [
    "MCPHealthLayer",
    "MCPHealthLayerKind",
    "MCPHealthSnapshot",
    "MCPHealthStatus",
    "CallerIdentity",
    "MCPDiscoverySnapshot",
    "MCPForwardingPlan",
    "MCPProtocolContext",
    "MCPProtocolGeneration",
    "aggregate_health_status",
]
