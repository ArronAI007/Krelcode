"""Task-scoped egress grants intended for a gateway or proxy backend."""

from __future__ import annotations

import ipaddress
import time
import uuid
from urllib.parse import urlparse
from typing import Sequence

from ..contracts.egress import (
    EgressProxyDecision,
    EgressProxyGrant,
    EgressProxyPort,
)


class LocalEgressProxyBroker(EgressProxyPort):
    def __init__(
        self,
        proxy_url: str,
        *,
        max_ttl_seconds: int = 900,
    ) -> None:
        self.proxy_url = str(proxy_url or "").strip()
        if not self.proxy_url:
            raise ValueError("Egress Proxy URL 不能为空")
        self.max_ttl_seconds = max(1, int(max_ttl_seconds))
        self._grants: dict[str, EgressProxyGrant] = {}

    def issue(
        self,
        *,
        task_id: str,
        tenant_id: str,
        environment_id: str = "",
        allowed_domains: Sequence[str],
        ttl_seconds: int = 300,
    ) -> EgressProxyGrant:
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
            metadata={"environment_id": environment_id},
        )
        self._grants[grant.grant_id] = grant
        return grant

    def authorize_url(
        self,
        grant_id: str,
        url: str,
    ) -> EgressProxyDecision:
        grant = self._grants.get(str(grant_id or ""))
        if grant is None or grant.expired:
            return EgressProxyDecision(
                allowed=False,
                reason="egress grant missing or expired",
                grant_id=str(grant_id or ""),
            )
        parsed = urlparse(str(url or ""))
        domain = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in {"http", "https"} or not domain:
            return EgressProxyDecision(
                allowed=False,
                reason="unsupported egress URL",
                domain=domain,
                grant_id=grant.grant_id,
            )
        if _is_ip_literal(domain) and not any(
            _domain_matches(domain, item)
            for item in grant.allowed_domains
        ):
            return EgressProxyDecision(
                allowed=False,
                reason="IP literal is not explicitly allowed",
                domain=domain,
                grant_id=grant.grant_id,
            )
        allowed = any(
            _domain_matches(domain, item)
            for item in grant.allowed_domains
        )
        return EgressProxyDecision(
            allowed=allowed,
            reason="" if allowed else "domain is not allowed",
            domain=domain,
            grant_id=grant.grant_id,
        )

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


__all__ = ["LocalEgressProxyBroker"]
