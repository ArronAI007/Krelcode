"""Task-scoped egress grants intended for a gateway or proxy backend."""

from __future__ import annotations

import ipaddress
import hashlib
import json
import socket
import time
import uuid
from urllib.parse import urlparse, urlsplit, urlunsplit
from typing import Callable, Mapping, Sequence

from ..contracts.egress import (
    EgressAuditRecord,
    EgressEnforcementEvidence,
    EgressEnforcementStatus,
    EgressProxyDecision,
    EgressProxyGrant,
    EgressProxyPort,
)


class EgressEnforcementError(RuntimeError):
    pass


def egress_enforcement_from_mapping(
    raw: Mapping[str, object] | None,
) -> EgressEnforcementEvidence | None:
    if not raw:
        return None
    direct_network_blocked = bool(
        raw.get("direct_network_blocked", False))
    proxy_only_route = bool(raw.get("proxy_only_route", False))
    dns_policy_enforced = bool(raw.get("dns_policy_enforced", False))
    redirect_rechecks = bool(raw.get("redirect_rechecks", False))
    audit_sink_available = bool(
        raw.get("audit_sink_available", False))
    source = str(raw.get("source") or "configuration")
    values = {
        "direct_network_blocked": direct_network_blocked,
        "proxy_only_route": proxy_only_route,
        "dns_policy_enforced": dns_policy_enforced,
        "redirect_rechecks": redirect_rechecks,
        "audit_sink_available": audit_sink_available,
        "source": source,
    }
    digest = str(raw.get("evidence_digest") or "")
    if not digest:
        digest = hashlib.sha256(json.dumps(
            values, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
    return EgressEnforcementEvidence(
        direct_network_blocked=direct_network_blocked,
        proxy_only_route=proxy_only_route,
        dns_policy_enforced=dns_policy_enforced,
        redirect_rechecks=redirect_rechecks,
        audit_sink_available=audit_sink_available,
        source=source,
        evidence_digest=digest,
        checked_at=float(str(raw.get("checked_at") or time.time())),
        metadata={
            key: value for key, value in raw.items()
            if key not in {
                "direct_network_blocked",
                "proxy_only_route",
                "dns_policy_enforced",
                "redirect_rechecks",
                "audit_sink_available",
                "source",
                "evidence_digest",
                "checked_at",
            }
        },
    )


class LocalEgressProxyBroker(EgressProxyPort):
    def __init__(
        self,
        proxy_url: str,
        *,
        max_ttl_seconds: int = 900,
        strict: bool = False,
        enforcement_evidence: EgressEnforcementEvidence | None = None,
        resolver: Callable[[str], Sequence[str]] | None = None,
    ) -> None:
        self.proxy_url = str(proxy_url or "").strip()
        if not self.proxy_url:
            raise ValueError("Egress Proxy URL 不能为空")
        self.max_ttl_seconds = max(1, int(max_ttl_seconds))
        self.strict = bool(strict)
        self.enforcement_evidence = enforcement_evidence
        self.resolver = resolver or _system_resolver
        self._grants: dict[str, EgressProxyGrant] = {}
        self._audit: list[EgressAuditRecord] = []

    def record_enforcement_evidence(
        self,
        evidence: EgressEnforcementEvidence,
    ) -> EgressEnforcementEvidence:
        if self.strict and not evidence.sufficient:
            raise EgressEnforcementError(
                "strict egress evidence is incomplete")
        self.enforcement_evidence = evidence
        return evidence

    def issue(
        self,
        *,
        task_id: str,
        tenant_id: str,
        environment_id: str = "",
        allowed_domains: Sequence[str],
        ttl_seconds: int = 300,
    ) -> EgressProxyGrant:
        evidence = self.enforcement_evidence or EgressEnforcementEvidence()
        if self.strict and not evidence.sufficient:
            raise EgressEnforcementError(
                "strict egress requires direct-network block, proxy-only "
                "route, DNS policy, redirect rechecks and audit sink")
        ttl = min(
            self.max_ttl_seconds,
            max(1, int(ttl_seconds)),
        )
        grant = EgressProxyGrant(
            grant_id=f"egress-{uuid.uuid4().hex}",
            proxy_url=self.proxy_url,
            token=uuid.uuid4().hex,
            allowed_domains=tuple(str(item) for item in allowed_domains),
            task_id=task_id,
            tenant_id=tenant_id,
            expires_at=time.time() + ttl,
            enforcement_evidence=evidence,
            metadata={
                "environment_id": environment_id,
                "enforcement_status": (
                    EgressEnforcementStatus.ENFORCED.value
                    if evidence.sufficient else
                    EgressEnforcementStatus.ADVISORY.value
                ),
            },
        )
        self._grants[grant.grant_id] = grant
        return grant

    def authorize_url(
        self,
        grant_id: str,
        url: str,
        *,
        redirect_from: str = "",
    ) -> EgressProxyDecision:
        grant = self._grants.get(str(grant_id or ""))
        if grant is None or grant.expired:
            return self._record_decision(
                grant=grant,
                url=url,
                allowed=False,
                reason="egress grant missing or expired",
                grant_id=str(grant_id or ""),
                redirect_from=redirect_from,
            )
        evidence = grant.enforcement_evidence or EgressEnforcementEvidence()
        if self.strict and not evidence.sufficient:
            return self._record_decision(
                grant=grant,
                url=url,
                allowed=False,
                reason="strict egress enforcement evidence is incomplete",
                grant_id=grant.grant_id,
                redirect_from=redirect_from,
            )
        parsed = urlparse(str(url or ""))
        domain = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in {"http", "https"} or not domain:
            return self._record_decision(
                grant=grant,
                url=url,
                allowed=False,
                reason="unsupported egress URL",
                domain=domain,
                grant_id=grant.grant_id,
                redirect_from=redirect_from,
            )
        if _is_ip_literal(domain) and not any(
            _domain_matches(domain, item)
            for item in grant.allowed_domains
        ):
            return self._record_decision(
                grant=grant,
                url=url,
                allowed=False,
                reason="IP literal is not explicitly allowed",
                domain=domain,
                grant_id=grant.grant_id,
                redirect_from=redirect_from,
            )
        allowed = any(
            _domain_matches(domain, item)
            for item in grant.allowed_domains
        )
        if not allowed:
            return self._record_decision(
                grant=grant,
                url=url,
                allowed=False,
                reason="domain is not allowed",
                domain=domain,
                grant_id=grant.grant_id,
                redirect_from=redirect_from,
            )
        resolved_ips = (
            self._resolved_ips(domain)
            if evidence.sufficient or self.strict else ()
        )
        if evidence.sufficient and not resolved_ips:
            return self._record_decision(
                grant=grant,
                url=url,
                allowed=False,
                reason="DNS resolution produced no address",
                domain=domain,
                grant_id=grant.grant_id,
                redirect_from=redirect_from,
            )
        forbidden = tuple(
            address for address in resolved_ips
            if _is_forbidden_address(address)
        )
        if forbidden:
            return self._record_decision(
                grant=grant,
                url=url,
                allowed=False,
                reason=(
                    "resolved address is private, loopback, link-local "
                    "or metadata"),
                domain=domain,
                grant_id=grant.grant_id,
                resolved_ips=resolved_ips,
                redirect_from=redirect_from,
            )
        return self._record_decision(
            grant=grant,
            url=url,
            allowed=allowed,
            reason="",
            domain=domain,
            grant_id=grant.grant_id,
            resolved_ips=resolved_ips,
            redirect_from=redirect_from,
        )

    def audit_records(self) -> tuple[EgressAuditRecord, ...]:
        return tuple(self._audit)

    def revoke(self, grant_id: str) -> bool:
        return self._grants.pop(str(grant_id or ""), None) is not None

    def revoke_environment(self, environment_id: str) -> tuple[str, ...]:
        revoked = tuple(
            grant_id for grant_id, grant in self._grants.items()
            if str(grant.metadata.get("environment_id") or "")
            == str(environment_id or "")
        )
        for grant_id in revoked:
            self._grants.pop(grant_id, None)
        return revoked

    def _resolved_ips(self, domain: str) -> tuple[str, ...]:
        if _is_ip_literal(domain):
            return (str(ipaddress.ip_address(domain)),)
        try:
            addresses = self.resolver(domain)
        except OSError:
            return ()
        output: list[str] = []
        for value in addresses:
            try:
                address = ipaddress.ip_address(str(value))
            except ValueError:
                continue
            output.append(str(address))
        return tuple(dict.fromkeys(output))

    def _record_decision(
        self,
        *,
        grant: EgressProxyGrant | None,
        url: str,
        allowed: bool,
        reason: str,
        grant_id: str,
        domain: str = "",
        resolved_ips: tuple[str, ...] = (),
        redirect_from: str = "",
    ) -> EgressProxyDecision:
        evidence = (
            grant.enforcement_evidence
            if grant is not None else self.enforcement_evidence
        ) or EgressEnforcementEvidence()
        status = (
            EgressEnforcementStatus.ENFORCED
            if evidence.sufficient else
            EgressEnforcementStatus.ADVISORY
        )
        audit_id = f"egress-audit-{uuid.uuid4().hex[:16]}"
        self._audit.append(EgressAuditRecord(
            audit_id=audit_id,
            grant_id=grant_id,
            task_id=grant.task_id if grant is not None else "",
            tenant_id=grant.tenant_id if grant is not None else "",
            url=_audit_url(url),
            domain=domain,
            resolved_ips=resolved_ips,
            allowed=allowed,
            reason=reason,
            enforcement_status=status,
            redirect_from=_audit_url(redirect_from),
        ))
        return EgressProxyDecision(
            allowed=allowed,
            reason=reason,
            domain=domain,
            grant_id=grant_id,
            resolved_ips=resolved_ips,
            enforcement_status=status,
            evidence_digest=evidence.evidence_digest,
            audit_id=audit_id,
        )


def _domain_matches(domain: str, allowed: str) -> bool:
    pattern = str(allowed or "").lower().rstrip(".")
    if pattern.startswith("*."):
        suffix = pattern[2:]
        return domain == suffix or domain.endswith("." + suffix)
    return domain == pattern


def _is_ip_literal(domain: str) -> bool:
    try:
        ipaddress.ip_address(domain)
        return True
    except ValueError:
        return False


def _is_forbidden_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return True
    return bool(
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


def _audit_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    hostname = parsed.hostname or ""
    if not hostname:
        return ""
    netloc = hostname
    if parsed.port is not None:
        netloc += f":{parsed.port}"
    return urlunsplit((
        parsed.scheme,
        netloc,
        parsed.path,
        "",
        "",
    ))


def _system_resolver(domain: str) -> tuple[str, ...]:
    try:
        records = socket.getaddrinfo(domain, None, type=socket.SOCK_STREAM)
    except OSError:
        return ()
    return tuple(dict.fromkeys(
        str(item[4][0]) for item in records
        if item and len(item) >= 5 and item[4]
    ))


__all__ = [
    "EgressEnforcementError",
    "LocalEgressProxyBroker",
    "egress_enforcement_from_mapping",
]
