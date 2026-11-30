"""In-memory Action-scoped credential broker."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from typing import Optional

from ..contracts.credentials import (
    CredentialBrokerPort,
    CredentialGrant,
    CredentialUseRequest,
)
from ..contracts.environment_models import SecretDelivery, SecretReference


class CredentialBrokerError(RuntimeError):
    """Credential resolution failed or violated its delivery contract."""


SecretResolver = Callable[[SecretReference, CredentialUseRequest], str]
SecretRevoker = Callable[[CredentialGrant], None]


class LocalCredentialBroker(CredentialBrokerPort):
    """Issue short-lived env grants without persisting secret plaintext."""

    def __init__(
        self,
        resolver: SecretResolver,
        *,
        on_revoke: Optional[SecretRevoker] = None,
        max_ttl_seconds: int = 900,
    ) -> None:
        self.resolver = resolver
        self.on_revoke = on_revoke
        self.max_ttl_seconds = max(1, int(max_ttl_seconds))
        self._grants: dict[str, CredentialGrant] = {}

    async def issue(self, request: CredentialUseRequest) -> CredentialGrant:
        self.revoke_expired()
        ttl = min(
            self.max_ttl_seconds,
            max(1, int(request.ttl_seconds)),
            *[
                max(1, int(reference.ttl_seconds))
                for reference in request.references
            ],
        )
        env: dict[str, str] = {}
        for reference in request.references:
            delivery = SecretDelivery(reference.delivery)
            if delivery is not SecretDelivery.ENV:
                raise CredentialBrokerError(
                    f"LocalCredentialBroker 不支持 {delivery.value} 投递")
            if not reference.allows_tool(request.tool_name):
                raise CredentialBrokerError(
                    f"Secret {reference.name!r} 不允许工具 {request.tool_name!r}")
            try:
                value = self.resolver(reference, request)
            except Exception as exc:
                if reference.required:
                    raise CredentialBrokerError(
                        f"无法解析 Secret {reference.name!r}: "
                        f"{type(exc).__name__}") from exc
                continue
            if not value:
                if reference.required:
                    raise CredentialBrokerError(
                        f"Secret {reference.name!r} 解析为空")
                continue
            env[reference.name] = value
        grant = CredentialGrant(
            grant_id=f"cred-{uuid.uuid4().hex}",
            references=request.references,
            env=env,
            expires_at=time.time() + ttl,
            metadata={
                "actor_id": request.actor_id,
                "tenant_id": request.tenant_id,
                "task_id": request.task_id,
                "action_id": request.action_id,
                "tool_name": request.tool_name,
                "environment_id": request.environment_id,
                "purpose": request.purpose,
            },
        )
        self._grants[grant.grant_id] = grant
        return grant

    async def revoke(self, grant_id: str) -> bool:
        grant = self._grants.pop(str(grant_id or ""), None)
        if grant is None:
            return False
        if self.on_revoke is not None:
            try:
                self.on_revoke(grant)
            except Exception:
                pass
        return True

    def revoke_expired(self) -> tuple[str, ...]:
        expired = tuple(
            grant_id for grant_id, grant in self._grants.items()
            if grant.expired
        )
        for grant_id in expired:
            grant = self._grants.pop(grant_id)
            if self.on_revoke is not None:
                try:
                    self.on_revoke(grant)
                except Exception:
                    pass
        return expired

    def revoke_environment(self, environment_id: str) -> tuple[str, ...]:
        """Revoke all live grants issued for one Environment."""

        expected = str(environment_id or "").strip()
        if not expected:
            return ()
        revoked = tuple(
            grant_id
            for grant_id, grant in self._grants.items()
            if str(grant.metadata.get("environment_id") or "") == expected
        )
        for grant_id in revoked:
            grant = self._grants.pop(grant_id)
            if self.on_revoke is not None:
                try:
                    self.on_revoke(grant)
                except Exception:
                    pass
        return revoked

    def rebind_environment(
        self,
        previous_environment_id: str,
        next_environment_id: str,
    ) -> tuple[str, ...]:
        del next_environment_id
        return self.revoke_environment(previous_environment_id)


__all__ = [
    "CredentialBrokerError",
    "LocalCredentialBroker",
    "SecretResolver",
    "SecretRevoker",
]
