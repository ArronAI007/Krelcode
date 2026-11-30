"""Task-scoped egress proxy grants and decisions."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence


@dataclass(frozen=True)
class EgressProxyGrant:
    grant_id: str
    proxy_url: str
    token: str = field(default="", repr=False)
    allowed_domains: tuple[str, ...] = ()
    task_id: str = ""
    tenant_id: str = ""
    issued_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "grant_id",
            str(self.grant_id or f"egress-{uuid.uuid4().hex[:16]}").strip(),
        )
        for name in ("proxy_url", "token", "task_id", "tenant_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.proxy_url:
            raise ValueError("EgressProxyGrant.proxy_url 不能为空")
        object.__setattr__(
            self,
            "allowed_domains",
            tuple(dict.fromkeys(
                str(item).strip().lower()
                for item in self.allowed_domains
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "issued_at", max(0.0, float(self.issued_at)))
        object.__setattr__(
            self, "expires_at", max(0.0, float(self.expires_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def expired(self) -> bool:
        return self.expires_at > 0 and time.time() >= self.expires_at

    @property
    def env(self) -> Mapping[str, str]:
        return MappingProxyType({
            "HTTP_PROXY": self.proxy_url,
            "HTTPS_PROXY": self.proxy_url,
            "ALL_PROXY": self.proxy_url,
            "NO_PROXY": "localhost,127.0.0.1,::1",
        })

    def to_dict(self) -> dict[str, object]:
        return {
            "grant_id": self.grant_id,
            "proxy_url": self.proxy_url,
            "allowed_domains": list(self.allowed_domains),
            "task_id": self.task_id,
            "tenant_id": self.tenant_id,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EgressProxyDecision:
    allowed: bool
    reason: str = ""
    domain: str = ""
    grant_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "domain": self.domain,
            "grant_id": self.grant_id,
            "metadata": dict(self.metadata),
        }


class EgressProxyPort(Protocol):
    def issue(
        self,
        *,
        task_id: str,
        tenant_id: str,
        environment_id: str = "",
        allowed_domains: Sequence[str],
        ttl_seconds: int = 300,
    ) -> EgressProxyGrant: ...

    def authorize_url(
        self,
        grant_id: str,
        url: str,
    ) -> EgressProxyDecision: ...

    def revoke(self, grant_id: str) -> bool: ...

    def revoke_environment(self, environment_id: str) -> tuple[str, ...]: ...


__all__ = [
    "EgressProxyDecision",
    "EgressProxyGrant",
    "EgressProxyPort",
]
