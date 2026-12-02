"""Task-scoped egress proxy grants and decisions."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence


class EgressEnforcementStatus(str, Enum):
    ADVISORY = "advisory"
    ENFORCED = "enforced"


@dataclass(frozen=True)
class EgressEnforcementEvidence:
    direct_network_blocked: bool = False
    proxy_only_route: bool = False
    dns_policy_enforced: bool = False
    redirect_rechecks: bool = False
    audit_sink_available: bool = False
    source: str = ""
    evidence_digest: str = ""
    checked_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "direct_network_blocked",
            "proxy_only_route",
            "dns_policy_enforced",
            "redirect_rechecks",
            "audit_sink_available",
        ):
            object.__setattr__(
                self, name, bool(getattr(self, name)))
        for name in ("source", "evidence_digest"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "checked_at", max(0.0, float(self.checked_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def sufficient(self) -> bool:
        return bool(
            self.source
            and self.evidence_digest
            and all((
                self.direct_network_blocked,
                self.proxy_only_route,
                self.dns_policy_enforced,
                self.redirect_rechecks,
                self.audit_sink_available,
            ))
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "direct_network_blocked": self.direct_network_blocked,
            "proxy_only_route": self.proxy_only_route,
            "dns_policy_enforced": self.dns_policy_enforced,
            "redirect_rechecks": self.redirect_rechecks,
            "audit_sink_available": self.audit_sink_available,
            "sufficient": self.sufficient,
            "source": self.source,
            "evidence_digest": self.evidence_digest,
            "checked_at": self.checked_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EgressAuditRecord:
    audit_id: str
    grant_id: str
    task_id: str
    tenant_id: str
    url: str
    domain: str
    resolved_ips: tuple[str, ...]
    allowed: bool
    reason: str
    enforcement_status: EgressEnforcementStatus | str
    redirect_from: str = ""
    recorded_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "audit_id", "grant_id", "task_id", "tenant_id",
            "url", "domain", "reason", "redirect_from",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.audit_id:
            raise ValueError("EgressAuditRecord.audit_id 不能为空")
        object.__setattr__(
            self,
            "resolved_ips",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.resolved_ips
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "allowed", bool(self.allowed))
        object.__setattr__(
            self,
            "enforcement_status",
            EgressEnforcementStatus(self.enforcement_status),
        )
        object.__setattr__(
            self, "recorded_at", max(0.0, float(self.recorded_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "audit_id": self.audit_id,
            "grant_id": self.grant_id,
            "task_id": self.task_id,
            "tenant_id": self.tenant_id,
            "url": self.url,
            "domain": self.domain,
            "resolved_ips": list(self.resolved_ips),
            "allowed": self.allowed,
            "reason": self.reason,
            "enforcement_status": EgressEnforcementStatus(
                self.enforcement_status).value,
            "redirect_from": self.redirect_from,
            "recorded_at": self.recorded_at,
        }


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
    enforcement_evidence: EgressEnforcementEvidence | None = None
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
        if (
            self.enforcement_evidence is not None
            and not isinstance(
                self.enforcement_evidence, EgressEnforcementEvidence)
        ):
            raise TypeError(
                "enforcement_evidence 必须是 EgressEnforcementEvidence")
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
            "enforcement_evidence": (
                self.enforcement_evidence.to_dict()
                if self.enforcement_evidence is not None else None),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class EgressProxyDecision:
    allowed: bool
    reason: str = ""
    domain: str = ""
    grant_id: str = ""
    resolved_ips: tuple[str, ...] = ()
    enforcement_status: EgressEnforcementStatus | str = (
        EgressEnforcementStatus.ADVISORY)
    evidence_digest: str = ""
    audit_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed", bool(self.allowed))
        for name in (
            "reason", "domain", "grant_id",
            "evidence_digest", "audit_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "resolved_ips",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.resolved_ips
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "enforcement_status",
            EgressEnforcementStatus(self.enforcement_status),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "domain": self.domain,
            "grant_id": self.grant_id,
            "resolved_ips": list(self.resolved_ips),
            "enforcement_status": EgressEnforcementStatus(
                self.enforcement_status).value,
            "evidence_digest": self.evidence_digest,
            "audit_id": self.audit_id,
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
        *,
        redirect_from: str = "",
    ) -> EgressProxyDecision: ...

    def audit_records(self) -> tuple[EgressAuditRecord, ...]: ...

    def revoke(self, grant_id: str) -> bool: ...

    def revoke_environment(self, environment_id: str) -> tuple[str, ...]: ...


__all__ = [
    "EgressAuditRecord",
    "EgressEnforcementEvidence",
    "EgressEnforcementStatus",
    "EgressProxyDecision",
    "EgressProxyGrant",
    "EgressProxyPort",
]
