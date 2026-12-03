"""JWT caller authentication for MCP gateway requests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Optional, Protocol

from krelcode.contracts.gateway_request import MCPGatewayRequest
from krelcode.contracts.mcp_context import CallerIdentity


class MCPCallerAuthError(RuntimeError):
    """The MCP caller token is missing, invalid or unauthorized."""


class JWKSTransport(Protocol):
    async def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> Mapping[str, Any]: ...


class UrllibJWKSTransport:
    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = max(1.0, float(timeout))

    async def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> Mapping[str, Any]:
        return await asyncio.to_thread(
            self._get_json, url, dict(headers or {}))

    def _get_json(
        self,
        url: str,
        headers: Mapping[str, str],
    ) -> Mapping[str, Any]:
        request = urllib.request.Request(
            url, headers=dict(headers), method="GET")
        try:
            with urllib.request.urlopen(
                request, timeout=self.timeout) as response:
                raw = response.read(1024 * 1024 + 1)
        except (urllib.error.URLError, OSError) as exc:
            raise MCPCallerAuthError(
                "MCP caller JWKS 获取失败") from exc
        if len(raw) > 1024 * 1024:
            raise MCPCallerAuthError("MCP caller JWKS 超过 1 MiB")
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MCPCallerAuthError("MCP caller JWKS 不是 JSON") from exc
        if not isinstance(value, Mapping):
            raise MCPCallerAuthError("MCP caller JWKS 必须是 object")
        return value


@dataclass(frozen=True)
class MCPCallerAuthConfig:
    issuer: str
    jwks_uri: str
    audience: str = ""
    required_scopes: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict)
    allow_delegation: bool = False
    require_delegation: bool = False
    leeway_seconds: float = 60.0
    jwks_ttl_seconds: float = 300.0

    def __post_init__(self) -> None:
        for name in ("issuer", "jwks_uri", "audience"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.issuer or not self.jwks_uri:
            raise ValueError("MCP caller auth 需要 issuer/jwks_uri")
        normalized = {
            str(key): (tuple(dict.fromkeys(
                str(item).strip()
                for item in (
                    (values,) if isinstance(values, str) else values
                )
                if str(item).strip()
            )))
            for key, values in dict(self.required_scopes).items()
        }
        object.__setattr__(
            self, "required_scopes", MappingProxyType(normalized))
        object.__setattr__(
            self, "allow_delegation", bool(self.allow_delegation))
        object.__setattr__(
            self, "require_delegation", bool(self.require_delegation))
        object.__setattr__(
            self, "leeway_seconds", max(0.0, float(self.leeway_seconds)))
        object.__setattr__(
            self,
            "jwks_ttl_seconds",
            max(1.0, float(self.jwks_ttl_seconds)),
        )


class MCPCallerTokenAuthenticator:
    """Validate RS256 caller JWTs, audience, scope and delegation claims."""

    def __init__(
        self,
        config: MCPCallerAuthConfig,
        *,
        transport: Optional[JWKSTransport] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.transport = transport or UrllibJWKSTransport()
        self.clock = clock
        self._jwks: Mapping[str, Any] = {}
        self._jwks_loaded_at = 0.0
        self._jwks_lock = asyncio.Lock()

    async def authenticate(
        self,
        request: MCPGatewayRequest,
    ) -> CallerIdentity:
        token = _credential_token(request.credential)
        if not token:
            raise MCPCallerAuthError("MCP caller token 缺失")
        claims = await self._verify(token)
        now = float(self.clock())
        issuer = str(claims.get("iss", "") or "").rstrip("/")
        if issuer != self.config.issuer.rstrip("/"):
            raise MCPCallerAuthError("MCP caller token issuer 不匹配")
        audience = self._audience(request)
        audiences = _strings(claims.get("aud"))
        if audience not in audiences:
            raise MCPCallerAuthError("MCP caller token audience 不匹配")
        expiry = _claim_time(claims, "exp", required=True)
        if expiry <= now - self.config.leeway_seconds:
            raise MCPCallerAuthError("MCP caller token 已过期")
        not_before = _claim_time(claims, "nbf")
        if not_before > now + self.config.leeway_seconds:
            raise MCPCallerAuthError("MCP caller token 尚未生效")
        scopes = set(_strings(
            claims.get("scp")
            or _scope_claim(claims.get("scope"))
        ))
        required = self._required_scopes(request)
        missing = tuple(sorted(required - scopes))
        if missing:
            raise MCPCallerAuthError(
                "MCP caller token 缺少 scope: " + ", ".join(missing))
        delegation = _delegation_subject(claims)
        if delegation and not self.config.allow_delegation:
            raise MCPCallerAuthError(
                "MCP caller token 含未允许的委托关系")
        if self.config.require_delegation and not delegation:
            raise MCPCallerAuthError(
                "MCP caller token 缺少委托主体")
        subject = str(claims.get("sub", "") or "").strip()
        tenant = str(
            claims.get("tenant_id")
            or claims.get("tenant")
            or "",
        ).strip()
        if not subject:
            raise MCPCallerAuthError("MCP caller token 缺少 sub")
        if not tenant:
            raise MCPCallerAuthError("MCP caller token 缺少 tenant_id")
        runtime_principal = str(request.context.principal_id or "").strip()
        if runtime_principal and runtime_principal != subject:
            raise MCPCallerAuthError(
                "MCP caller token sub 与运行时 principal 不一致")
        runtime_tenant = str(request.context.tenant_id or "").strip()
        if runtime_tenant not in {"", "local"} and runtime_tenant != tenant:
            raise MCPCallerAuthError(
                "MCP caller token tenant_id 与运行时 tenant 不一致")
        claims_digest = hashlib.sha256(json.dumps(
            claims,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        return CallerIdentity(
            principal_id=subject,
            tenant_id=tenant,
            organization_id=str(
                claims.get("org_id")
                or claims.get("organization_id")
                or "",
            ).strip(),
            auth_method="mcp-jwt",
            authenticated=True,
            claims_digest=claims_digest,
            metadata={
                "issuer": issuer,
                "audience": audience,
                "scopes": tuple(sorted(scopes)),
                "delegated_by": delegation,
            },
        )

    async def _verify(self, token: str) -> Mapping[str, Any]:
        parts = str(token).split(".")
        if len(parts) != 3:
            raise MCPCallerAuthError("MCP caller token 不是 JWT")
        header = _json_b64(parts[0])
        if header.get("alg") != "RS256":
            raise MCPCallerAuthError("MCP caller token 只接受 RS256")
        claims = _json_b64(parts[1])
        key = await self._select_key(str(header.get("kid", "") or ""))
        if not _verify_rs256(
            _b64url_decode(parts[2]),
            f"{parts[0]}.{parts[1]}".encode("ascii"),
            key,
        ):
            raise MCPCallerAuthError("MCP caller token 签名无效")
        return claims

    async def _select_key(self, kid: str) -> dict[str, str]:
        async with self._jwks_lock:
            if (
                not self._jwks
                or float(self.clock()) - self._jwks_loaded_at
                > self.config.jwks_ttl_seconds
            ):
                self._jwks = await self.transport.get_json(
                    self.config.jwks_uri)
                self._jwks_loaded_at = float(self.clock())
            keys = self._jwks.get("keys")
        candidates = [
            item for item in (keys if isinstance(keys, list) else ())
            if isinstance(item, Mapping)
            and item.get("kty") == "RSA"
            and (not kid or str(item.get("kid", "")) == kid)
        ]
        if len(candidates) != 1:
            raise MCPCallerAuthError("MCP caller JWKS 未找到唯一 RSA key")
        item = candidates[0]
        if not item.get("n") or not item.get("e"):
            raise MCPCallerAuthError("MCP caller JWKS RSA key 缺少 n/e")
        return {"n": str(item["n"]), "e": str(item["e"])}

    def _audience(self, request: MCPGatewayRequest) -> str:
        if self.config.audience:
            return self.config.audience
        configured = str(
            request.context.metadata.get("mcp_audience")
            or request.context.metadata.get("mcp_resource")
            or "",
        ).strip()
        if configured:
            return configured
        return f"mcp://{request.server}"

    def _required_scopes(
        self,
        request: MCPGatewayRequest,
    ) -> set[str]:
        values: set[str] = set()
        for key in (
            f"{request.server}:{request.tool}",
            request.server,
            "*",
        ):
            values.update(self.config.required_scopes.get(key, ()))
        return values


def _credential_token(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        return str(
            value.get("access_token")
            or value.get("token")
            or "",
        ).strip()
    return ""


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(item for item in value.split() if item)
    if isinstance(value, Sequence) and not isinstance(
            value, (bytes, bytearray, str)):
        return tuple(str(item) for item in value if str(item))
    return ()


def _scope_claim(value: object) -> Sequence[str]:
    return _strings(value)


def _claim_time(
    claims: Mapping[str, Any],
    name: str,
    *,
    required: bool = False,
) -> float:
    value = claims.get(name)
    if value is None:
        if required:
            raise MCPCallerAuthError(
                f"MCP caller token 缺少 {name}")
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise MCPCallerAuthError(
            f"MCP caller token {name} 无效") from exc


def _delegation_subject(claims: Mapping[str, Any]) -> str:
    actor = claims.get("act")
    if isinstance(actor, Mapping):
        subject = str(actor.get("sub") or "").strip()
        if subject:
            return subject
    return str(claims.get("delegated_by") or "").strip()


def _b64url_decode(value: str) -> bytes:
    raw = str(value or "")
    padding = "=" * ((4 - len(raw) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(raw + padding)
    except (TypeError, ValueError) as exc:
        raise MCPCallerAuthError("MCP caller JWT base64url 无效") from exc


def _json_b64(value: str) -> Mapping[str, Any]:
    try:
        parsed = json.loads(_b64url_decode(value).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MCPCallerAuthError("MCP caller JWT JSON 字段无效") from exc
    if not isinstance(parsed, Mapping):
        raise MCPCallerAuthError("MCP caller JWT JSON 字段必须是 object")
    return parsed


_SHA256_DIGEST_INFO = bytes.fromhex(
    "3031300d060960864801650304020105000420"
)


def _verify_rs256(
    signature: bytes,
    message: bytes,
    jwk: Mapping[str, str],
) -> bool:
    try:
        modulus_bytes = _b64url_decode(jwk["n"])
        exponent_bytes = _b64url_decode(jwk["e"])
        modulus = int.from_bytes(modulus_bytes, "big")
        exponent = int.from_bytes(exponent_bytes, "big")
    except (KeyError, ValueError, TypeError):
        return False
    if modulus <= 0 or exponent <= 0:
        return False
    key_size = (modulus.bit_length() + 7) // 8
    if key_size <= 0 or len(signature) != key_size:
        return False
    decoded = pow(int.from_bytes(signature, "big"), exponent, modulus)
    encoded = decoded.to_bytes(key_size, "big")
    digest = hashlib.sha256(message).digest()
    expected_tail = _SHA256_DIGEST_INFO + digest
    padding_len = key_size - len(expected_tail) - 3
    if padding_len < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * padding_len + b"\x00" + expected_tail
    return secrets.compare_digest(encoded, expected)


__all__ = [
    "MCPCallerAuthConfig",
    "MCPCallerAuthError",
    "MCPCallerTokenAuthenticator",
    "JWKSTransport",
    "UrllibJWKSTransport",
]
