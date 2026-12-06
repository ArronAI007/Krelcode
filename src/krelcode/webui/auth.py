"""Local role tokens and an SSO-injection point for the Web control plane."""

from __future__ import annotations

import hmac
from typing import Mapping, Optional, Protocol

ROLE_VIEWER = "viewer"
ROLE_OPERATOR = "operator"
ROLE_ADMIN = "admin"
ROLES = (ROLE_VIEWER, ROLE_OPERATOR, ROLE_ADMIN)


class WebUIAuthenticatorPort(Protocol):
    def role_for(self, token: str) -> Optional[str]: ...


class LocalRoleAuthenticator:
    """Map local bearer tokens to roles; SSO can inject this same port."""

    def __init__(
        self,
        admin_token: str,
        roles: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._tokens: dict[str, str] = {
            str(admin_token): ROLE_ADMIN,
        }
        for role, token in (roles or {}).items():
            if role in ROLES and token:
                self._tokens[str(token)] = str(role)

    def role_for(self, token: str) -> Optional[str]:
        candidate = str(token or "")
        for value, role in self._tokens.items():
            if hmac.compare_digest(value, candidate):
                return role
        return None


def role_at_least(role: Optional[str], required: str) -> bool:
    order = {ROLE_VIEWER: 0, ROLE_OPERATOR: 1, ROLE_ADMIN: 2}
    return order.get(str(role), -1) >= order.get(str(required), 99)


__all__ = [
    "LocalRoleAuthenticator",
    "ROLE_ADMIN",
    "ROLE_OPERATOR",
    "ROLE_VIEWER",
    "ROLES",
    "WebUIAuthenticatorPort",
    "role_at_least",
]
