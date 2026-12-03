"""Enterprise Agent identity lifecycle and validation contracts."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


def _text(value: object) -> str:
    return str(value or "").strip()


class AgentIdentityStatus(str, Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    REVOKED = "revoked"
    EXPIRED = "expired"


@dataclass(frozen=True)
class AgentIdentityRecord:
    identity_id: str
    tenant_id: str
    owner_principal_id: str
    display_name: str = ""
    status: AgentIdentityStatus | str = AgentIdentityStatus.ACTIVE
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    labels: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "identity_id", "tenant_id", "owner_principal_id", "display_name",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.identity_id or not self.tenant_id or not self.owner_principal_id:
            raise ValueError(
                "AgentIdentityRecord 缺少 identity/tenant/owner")
        object.__setattr__(self, "status", AgentIdentityStatus(self.status))
        for name in ("created_at", "updated_at", "expires_at"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "labels", MappingProxyType(dict(self.labels)))

    @property
    def expired(self) -> bool:
        return self.expires_at > 0 and time.time() >= self.expires_at

    def to_dict(self) -> dict[str, object]:
        return {
            "identity_id": self.identity_id,
            "tenant_id": self.tenant_id,
            "owner_principal_id": self.owner_principal_id,
            "display_name": self.display_name,
            "status": AgentIdentityStatus(self.status).value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "labels": dict(self.labels),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "AgentIdentityRecord":
        labels = raw.get("labels")
        return cls(
            identity_id=str(raw.get("identity_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            owner_principal_id=str(raw.get("owner_principal_id") or ""),
            display_name=str(raw.get("display_name") or ""),
            status=str(raw.get("status") or AgentIdentityStatus.ACTIVE.value),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            expires_at=float(str(raw.get("expires_at") or 0.0)),
            labels=dict(labels) if isinstance(labels, Mapping) else {},
        )


@dataclass(frozen=True)
class AgentIdentityEvidence:
    identity_id: str = ""
    tenant_id: str = ""
    owner_principal_id: str = ""
    status: str = ""
    valid: bool = False
    reason: str = ""
    registry_digest: str = ""
    checked_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "identity_id", "tenant_id", "owner_principal_id", "status",
            "reason", "registry_digest",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(self, "valid", bool(self.valid))
        object.__setattr__(
            self, "checked_at", max(0.0, float(self.checked_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "identity_id": self.identity_id,
            "tenant_id": self.tenant_id,
            "owner_principal_id": self.owner_principal_id,
            "status": self.status,
            "valid": self.valid,
            "reason": self.reason,
            "registry_digest": self.registry_digest,
            "checked_at": self.checked_at,
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object] | None,
    ) -> "AgentIdentityEvidence":
        values = raw if isinstance(raw, Mapping) else {}
        return cls(
            identity_id=str(values.get("identity_id") or ""),
            tenant_id=str(values.get("tenant_id") or ""),
            owner_principal_id=str(
                values.get("owner_principal_id") or ""),
            status=str(values.get("status") or ""),
            valid=bool(values.get("valid", False)),
            reason=str(values.get("reason") or ""),
            registry_digest=str(values.get("registry_digest") or ""),
            checked_at=float(str(values.get("checked_at") or 0.0)),
        )


class AgentIdentityRegistryPort(Protocol):
    def evidence(
        self,
        identity_id: str,
        *,
        tenant_id: str = "",
        principal_id: str = "",
        require_owner_match: bool = False,
    ) -> AgentIdentityEvidence: ...


__all__ = [
    "AgentIdentityEvidence",
    "AgentIdentityRecord",
    "AgentIdentityRegistryPort",
    "AgentIdentityStatus",
]
