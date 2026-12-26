"""Secret-reference resolution for MCP transport configuration."""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Mapping
from typing import Any

from krelcode.contracts.environment_models import SecretReference


_SECRET_TOKEN = re.compile(
    r"(?:secret://(?:env/)?|env://)([A-Za-z_][A-Za-z0-9_]*)")
_SECRET_HEADER_PATTERNS = (
    "authorization",
    "proxy-authorization",
    "cookie",
    "*-api-key",
    "x-api-key",
    "*token*",
    "*secret*",
)
_OAUTH_SECRET_FIELDS = frozenset({
    "access_token",
    "refresh_token",
    "client_secret",
})


class MCPSecretConfigError(ValueError):
    """An MCP credential is plaintext or cannot be resolved."""


def resolve_mcp_secrets(
    headers: Mapping[str, Any],
    oauth: Mapping[str, Any],
    *,
    proxy_url: str = "",
    require_references: bool = False,
    environ: Mapping[str, str] | None = None,
) -> tuple[
    dict[str, str],
    dict[str, Any],
    str,
    tuple[SecretReference, ...],
    tuple[str, ...],
]:
    env = os.environ if environ is None else environ
    references: list[SecretReference] = []
    values: list[str] = []

    def resolve(
        value: Any,
        *,
        name: str,
        sensitive: bool,
    ) -> str:
        text = str(value or "")
        if not text:
            return ""
        names = _SECRET_TOKEN.findall(text)
        if not names:
            if sensitive and require_references:
                raise MCPSecretConfigError(
                    f"MCP {name} 必须使用 secret://env/NAME 引用")
            return text
        resolved_text = text
        for reference in names:
            resolved = str(env.get(reference, "") or "")
            if not resolved:
                raise MCPSecretConfigError(
                    f"MCP SecretRef {name} 引用的环境变量未设置: {reference}")
            references.append(SecretReference(
                name=name,
                reference=reference,
                metadata={"transport": "mcp"},
            ))
            values.append(resolved)
            resolved_text = re.sub(
                rf"(?:secret://(?:env/)?|env://){re.escape(reference)}",
                lambda _match: resolved,
                resolved_text,
            )
        return resolved_text

    resolved_headers = {
        str(key): resolve(
            value,
            name=f"headers.{key}",
            sensitive=_secret_header(str(key)),
        )
        for key, value in dict(headers).items()
    }
    resolved_oauth = dict(oauth)
    for key in _OAUTH_SECRET_FIELDS:
        if key in resolved_oauth:
            resolved_oauth[key] = resolve(
                resolved_oauth[key],
                name=f"oauth.{key}",
                sensitive=True,
            )
    resolved_proxy = resolve(
        proxy_url,
        name="egress.proxy_url",
        sensitive=bool(proxy_url),
    )
    return (
        resolved_headers,
        resolved_oauth,
        resolved_proxy,
        tuple(references),
        tuple(dict.fromkeys(values)),
    )


def _secret_header(name: str) -> bool:
    lowered = str(name or "").strip().lower()
    return any(
        fnmatch.fnmatchcase(lowered, pattern)
        for pattern in _SECRET_HEADER_PATTERNS
    )


__all__ = [
    "MCPSecretConfigError",
    "resolve_mcp_secrets",
]
