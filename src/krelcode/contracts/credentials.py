"""Action-scoped credential broker contracts."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Sequence

from .environment_models import SecretDelivery, SecretReference


@dataclass(frozen=True)
class CredentialUseRequest:
    references: tuple[SecretReference, ...]
    actor_id: str
    tenant_id: str
    task_id: str = ""
    action_id: str = ""
    tool_name: str = ""
    environment_id: str = ""
    purpose: str = ""
    ttl_seconds: int = 300
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "references", tuple(self.references))
        for name in (
            "actor_id", "tenant_id", "task_id", "action_id", "tool_name",
            "environment_id", "purpose",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.actor_id or not self.tenant_id:
            raise ValueError("CredentialUseRequest 缺少 actor/tenant")
        object.__setattr__(
            self, "ttl_seconds", max(1, int(self.ttl_seconds)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class CredentialGrant:
    """Short-lived process injection values; never persisted verbatim."""

    grant_id: str
    references: tuple[SecretReference, ...]
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    expires_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "grant_id", str(self.grant_id or "").strip())
        if not self.grant_id:
            raise ValueError("CredentialGrant.grant_id 不能为空")
        object.__setattr__(self, "references", tuple(self.references))
        object.__setattr__(
            self, "env", MappingProxyType(dict(self.env)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def expired(self) -> bool:
        return self.expires_at > 0 and time.time() >= self.expires_at

    @property
    def secret_env(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.env))

    def to_dict(self) -> dict[str, object]:
        return {
            "grant_id": self.grant_id,
            "references": [
                {
                    "name": item.name,
                    "reference": item.reference,
                    "delivery": SecretDelivery(item.delivery).value,
                    "ttl_seconds": item.ttl_seconds,
                }
                for item in self.references
            ],
            "expires_at": self.expires_at,
            "env_names": sorted(self.env),
            "metadata": dict(self.metadata),
        }


class CredentialBrokerPort(Protocol):
    async def issue(self, request: CredentialUseRequest) -> CredentialGrant: ...

    async def revoke(self, grant_id: str) -> bool: ...

    def revoke_environment(self, environment_id: str) -> tuple[str, ...]: ...

    def rebind_environment(
        self,
        previous_environment_id: str,
        next_environment_id: str,
    ) -> tuple[str, ...]: ...


def credential_references_for_tool(
    references: Sequence[SecretReference],
    tool_name: str,
) -> tuple[SecretReference, ...]:
    return tuple(
        reference for reference in references
        if reference.allows_tool(tool_name)
    )


__all__ = [
    "CredentialBrokerPort",
    "CredentialGrant",
    "CredentialUseRequest",
    "credential_references_for_tool",
]
