"""Local role tokens and an SSO-injection point for the Web control plane."""

from __future__ import annotations

import hmac
import time
from pathlib import Path
from typing import Callable, Mapping, Optional, Protocol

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
        *,
        role_tokens_path: Optional[Path | str] = None,
    ) -> None:
        self._role_tokens_path = Path(role_tokens_path) if role_tokens_path else None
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

    def rotate(self, role: str) -> str:
        import secrets

        selected = str(role or "")
        if selected not in ROLES:
            raise ValueError(f"未知 role: {selected}")
        token = secrets.token_urlsafe(32)
        self._tokens = {
            value: current for value, current in self._tokens.items()
            if current != selected
        }
        self._tokens[token] = selected
        if self._role_tokens_path is not None:
            RoleTokenStore(self._role_tokens_path).save({
                current: value
                for value, current in self._tokens.items()
                if current != ROLE_ADMIN
            })
        return token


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


def _b64decode(value: str) -> bytes:
    import base64

    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _jwt_claims(token: str) -> tuple[dict[str, object], str] | None:
    import json

    parts = str(token or "").split(".")
    if len(parts) != 3:
        return None
    try:
        header = json.loads(_b64decode(parts[0]).decode("utf-8"))
        payload = json.loads(_b64decode(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(header, dict) or not isinstance(payload, dict):
        return None
    return payload, str(header.get("alg") or "")


def _float_claim(value: object) -> float | None:
    if value is None:
        return 0.0
    if not isinstance(value, (int, float, str)):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _claim_roles(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in value)
    return ()


class OIDCAuthenticator:
    """OIDC/JWT role adapter with signed-claim verification.

    Production can inject a verifier backed by the IdP JWKS/cryptography
    library.  HS256 is supported for local/test deployments without extra
    dependencies.  Unsigned or unknown algorithms are rejected.
    """

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        secret: str = "",
        verifier: Optional[Callable[[str], Mapping[str, object]]] = None,
        role_claim: str = "roles",
        default_role: str = ROLE_VIEWER,
    ) -> None:
        self.issuer = str(issuer or "")
        self.audience = str(audience or "")
        self.secret = str(secret or "")
        self.verifier = verifier
        self.role_claim = str(role_claim or "roles")
        self.default_role = (
            default_role if default_role in ROLES else ROLE_VIEWER)

    def role_for(self, token: str) -> Optional[str]:
        claims = self._verified_claims(token)
        if claims is None:
            return None
        now = time.time()
        expires = _float_claim(claims.get("exp"))
        not_before = _float_claim(claims.get("nbf"))
        if expires is None or not_before is None:
            return None
        if expires and now >= expires:
            return None
        if not_before and now < not_before:
            return None
        if self.issuer and str(claims.get("iss") or "") != self.issuer:
            return None
        audience = claims.get("aud")
        if self.audience and self.audience not in _claim_roles(audience):
            return None
        roles = _claim_roles(claims.get(self.role_claim))
        selected = [role for role in roles if role in ROLES]
        if not selected:
            return self.default_role
        order = {ROLE_VIEWER: 0, ROLE_OPERATOR: 1, ROLE_ADMIN: 2}
        return max(selected, key=lambda role: order[role])

    def _verified_claims(self, token: str) -> Optional[Mapping[str, object]]:
        if self.verifier is not None:
            try:
                claims = self.verifier(token)
            except Exception:
                return None
            return claims if isinstance(claims, Mapping) else None
        parsed = _jwt_claims(token)
        if parsed is None:
            return None
        payload, algorithm = parsed
        if algorithm != "HS256" or not self.secret:
            return None
        import hashlib
        import hmac

        parts = token.split(".")
        signing_input = f"{parts[0]}.{parts[1]}".encode("utf-8")
        expected = hmac.new(
            self.secret.encode("utf-8"), signing_input, hashlib.sha256
        ).digest()
        try:
            supplied = _b64decode(parts[2])
        except ValueError:
            return None
        if not hmac.compare_digest(expected, supplied):
            return None
        return payload


class SAMLAuthenticator:
    """SAML adapter with an explicit signature verifier injection point.

    XML signature validation must be performed by the injected verifier; this
    adapter never trusts an unverified assertion.
    """

    def __init__(
        self,
        assertion_verifier: Callable[[str], Mapping[str, object]],
        *,
        role_claim: str = "roles",
        default_role: str = ROLE_VIEWER,
    ) -> None:
        self.assertion_verifier = assertion_verifier
        self.role_claim = str(role_claim or "roles")
        self.default_role = (
            default_role if default_role in ROLES else ROLE_VIEWER)

    def role_for(self, assertion: str) -> Optional[str]:
        try:
            claims = self.assertion_verifier(assertion)
        except Exception:
            return None
        if not isinstance(claims, Mapping):
            return None
        roles = _claim_roles(claims.get(self.role_claim))
        selected = [role for role in roles if role in ROLES]
        return selected[0] if selected else self.default_role


__all__ += [
    "OIDCAuthenticator",
    "SAMLAuthenticator",
]


class RoleTokenStore:
    """Persist local role tokens in a 0600 JSON file."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, str]:
        import json

        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        values = raw.get("roles") if isinstance(raw, Mapping) else None
        if not isinstance(values, Mapping):
            return {}
        return {
            str(role): str(token)
            for role, token in values.items()
            if role in ROLES and token
        }

    def save(self, roles: Mapping[str, str]) -> None:
        import json
        import os
        import tempfile

        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"schema_version": 1, "roles": dict(roles)},
            ensure_ascii=False, indent=2,
        ) + "\n"
        fd, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}.", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass


__all__.append("RoleTokenStore")
