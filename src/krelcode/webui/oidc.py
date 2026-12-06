"""OIDC JWKS/JWT verifier adapter with optional cryptography support."""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Callable, Mapping, Optional

from .auth import _b64decode, _jwt_claims


class OIDCJWKSVerifier:
    """Verify RS256 JWTs against a cached JWKS document.

    ``cryptography`` is optional: without it the verifier fails closed instead
    of accepting an unverified token.  ``fetcher`` can inject a team-specific
    HTTP client or a static test JWKS.
    """

    def __init__(
        self,
        *,
        audience: str,
        issuer: str,
        jwks_url: str = "",
        jwks: Optional[Mapping[str, object]] = None,
        fetcher: Optional[Callable[[str], Mapping[str, object]]] = None,
        cache_seconds: float = 300.0,
    ) -> None:
        self.audience = str(audience or "")
        self.issuer = str(issuer or "")
        self.jwks_url = str(jwks_url or "")
        self.jwks = dict(jwks) if isinstance(jwks, Mapping) else None
        self.fetcher = fetcher
        self.cache_seconds = max(1.0, float(cache_seconds))
        self._loaded_at = 0.0

    def __call__(self, token: str) -> Mapping[str, object]:
        return self.verify(token)

    def verify(self, token: str) -> Mapping[str, object]:
        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import padding, rsa
        except ImportError as exc:
            raise RuntimeError(
                "OIDCJWKSVerifier 需要 cryptography 或注入自定义 verifier"
            ) from exc
        parsed = _jwt_claims(token)
        if parsed is None:
            raise ValueError("invalid JWT")
        claims, algorithm = parsed
        if algorithm != "RS256":
            raise ValueError(f"unsupported JWT alg: {algorithm}")
        header = _jwt_header(token)
        kid = str(header.get("kid") or "")
        key = self._key(kid)
        if key is None:
            raise ValueError("JWKS key not found")
        n = int.from_bytes(_b64decode(str(key["n"])), "big")
        e = int.from_bytes(_b64decode(str(key["e"])), "big")
        public = rsa.RSAPublicNumbers(e, n).public_key()
        parts = token.split(".")
        try:
            signature = _b64decode(parts[2])
        except ValueError as exc:
            raise ValueError("invalid JWT signature") from exc
        public.verify(
            signature,
            f"{parts[0]}.{parts[1]}".encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return claims

    def _key(self, kid: str) -> Optional[Mapping[str, object]]:
        for attempt in range(2):
            keys = self._keys(refresh=attempt > 0)
            for item in keys:
                if not isinstance(item, Mapping):
                    continue
                if str(item.get("kid") or "") != kid:
                    continue
                if str(item.get("kty") or "") != "RSA":
                    continue
                return item
        return None

    def _keys(self, *, refresh: bool) -> list[Mapping[str, object]]:
        now = time.monotonic()
        if (
            not refresh and self.jwks is not None
            and now - self._loaded_at < self.cache_seconds
        ):
            values = self.jwks.get("keys") if isinstance(self.jwks, Mapping) else None
            return [item for item in values if isinstance(item, Mapping)] if isinstance(values, list) else []
        if self.fetcher is not None and self.jwks_url:
            self.jwks = dict(self.fetcher(self.jwks_url))
        elif self.jwks is None and self.jwks_url:
            with urllib.request.urlopen(self.jwks_url, timeout=10.0) as response:
                value = json.loads(response.read().decode("utf-8"))
            self.jwks = value if isinstance(value, dict) else {}
        self._loaded_at = now
        values = self.jwks.get("keys") if isinstance(self.jwks, Mapping) else None
        return [item for item in values if isinstance(item, Mapping)] if isinstance(values, list) else []


def _jwt_header(token: str) -> Mapping[str, object]:
    parts = str(token or "").split(".")
    if len(parts) != 3:
        return {}
    try:
        value = json.loads(_b64decode(parts[0]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, Mapping) else {}


__all__ = ["OIDCJWKSVerifier"]
