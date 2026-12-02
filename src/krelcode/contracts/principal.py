"""Verified caller principal shared by Agent, LLM and MCP gateways."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class PrincipalVerificationSource(str, Enum):
    LOCAL = "local"
    RUNTIME_CONTEXT = "runtime_context"
    JWT = "mcp-jwt"
    MTLS = "mtls"
    API_KEY = "api-key"
    TEST = "test"


@dataclass(frozen=True)
class VerifiedPrincipal:
    """One trusted policy subject after ingress authentication."""

    principal_id: str
    tenant_id: str
    organization_id: str = ""
    auth_method: str = ""
    source: PrincipalVerificationSource | str = (
        PrincipalVerificationSource.RUNTIME_CONTEXT)
    trust_domain: str = ""
    authenticated: bool = False
    scopes: tuple[str, ...] = ()
    claims_digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "principal_id",
            "tenant_id",
            "organization_id",
            "auth_method",
            "trust_domain",
            "claims_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "source", PrincipalVerificationSource(self.source))
        object.__setattr__(self, "authenticated", bool(self.authenticated))
        object.__setattr__(
            self,
            "scopes",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.scopes
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        if self.authenticated and (
            not self.principal_id
            or not self.tenant_id
            or not self.auth_method
        ):
            raise ValueError(
                "VerifiedPrincipal 已认证时必须提供 "
                "principal/tenant/auth_method")

    @property
    def local(self) -> bool:
        return (
            self.principal_id in {"", "local"}
            or self.tenant_id in {"", "local"}
            or self.source is PrincipalVerificationSource.LOCAL
        )

    @property
    def identity_digest(self) -> str:
        payload = {
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "organization_id": self.organization_id,
            "auth_method": self.auth_method,
            "source": PrincipalVerificationSource(self.source).value,
            "trust_domain": self.trust_domain,
            "authenticated": self.authenticated,
            "scopes": self.scopes,
            "claims_digest": self.claims_digest,
        }
        return hashlib.sha256(json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, object]:
        return {
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "organization_id": self.organization_id,
            "auth_method": self.auth_method,
            "source": PrincipalVerificationSource(self.source).value,
            "trust_domain": self.trust_domain,
            "authenticated": self.authenticated,
            "scopes": list(self.scopes),
            "claims_digest": self.claims_digest,
            "identity_digest": self.identity_digest,
            "metadata": dict(self.metadata),
        }


__all__ = [
    "PrincipalVerificationSource",
    "VerifiedPrincipal",
]
