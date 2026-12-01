"""Shared MCP HTTP admission and bounded-I/O policy."""

from __future__ import annotations

import ipaddress
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Mapping, Sequence


class MCPHTTPPolicyError(ValueError):
    """An MCP HTTP request violates the configured transport boundary."""


@dataclass(frozen=True)
class MCPHTTPPolicy:
    proxy_url: str = field(default="", repr=False)
    allowed_domains: tuple[str, ...] = ()
    require_proxy: bool = False
    max_request_bytes: int = 8 * 1024 * 1024
    max_response_bytes: int = 16 * 1024 * 1024
    max_sse_event_bytes: int = 4 * 1024 * 1024
    max_sse_buffer_bytes: int = 8 * 1024 * 1024
    max_sse_event_lines: int = 100_000
    max_sse_parse_seconds: float = 300.0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "proxy_url", str(self.proxy_url or "").strip())
        object.__setattr__(
            self,
            "allowed_domains",
            tuple(dict.fromkeys(
                str(item).strip().lower().rstrip(".")
                for item in self.allowed_domains
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "require_proxy", bool(self.require_proxy))
        for name, minimum in (
            ("max_request_bytes", 1),
            ("max_response_bytes", 1),
            ("max_sse_event_bytes", 1),
            ("max_sse_buffer_bytes", 1),
            ("max_sse_event_lines", 1),
        ):
            object.__setattr__(
                self, name, max(minimum, int(getattr(self, name))))
        object.__setattr__(
            self,
            "max_sse_parse_seconds",
            max(0.1, float(self.max_sse_parse_seconds)),
        )
        if self.require_proxy and not self.proxy_url:
            raise MCPHTTPPolicyError(
                "MCP HTTP 要求受控 egress，但未配置 proxy_url")
        if self.proxy_url:
            parsed = urllib.parse.urlparse(self.proxy_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise MCPHTTPPolicyError("MCP egress proxy_url 必须是 http(s)")

    def authorize_url(self, url: str) -> str:
        parsed = urllib.parse.urlparse(str(url or ""))
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise MCPHTTPPolicyError("MCP HTTP URL 必须是 http(s)")
        if parsed.username or parsed.password:
            raise MCPHTTPPolicyError("MCP HTTP URL 不允许内嵌凭据")
        hostname = parsed.hostname.lower().rstrip(".")
        if _is_ip_literal(hostname) and not _domain_allowed(
                hostname, self.allowed_domains):
            raise MCPHTTPPolicyError(
                "MCP HTTP IP literal 必须显式加入 egress allowlist")
        if self.allowed_domains and not _domain_allowed(
                hostname, self.allowed_domains):
            raise MCPHTTPPolicyError(
                f"MCP HTTP 域名不在 egress allowlist: {hostname}")
        if self.require_proxy and not self.proxy_url:
            raise MCPHTTPPolicyError("MCP HTTP 禁止未经代理的直连")
        if self.require_proxy and urllib.request.proxy_bypass(hostname):
            raise MCPHTTPPolicyError(
                f"MCP HTTP 目标命中 proxy bypass，拒绝直连: {hostname}")
        return hostname

    def validate_request_size(self, size: int) -> None:
        if int(size) > self.max_request_bytes:
            raise MCPHTTPPolicyError(
                "MCP HTTP request 超过 max_request_bytes")

    def validate_response_size(self, size: int) -> None:
        if int(size) > self.max_response_bytes:
            raise MCPHTTPPolicyError(
                "MCP HTTP response 超过 max_response_bytes")

    def proxy_map(self) -> Mapping[str, str]:
        if not self.proxy_url:
            return {}
        return {
            "http": self.proxy_url,
            "https": self.proxy_url,
        }


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        del req, fp, code, msg, headers, newurl
        return None


def build_http_opener(
    policy: MCPHTTPPolicy,
) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_RejectRedirects()]
    if policy.proxy_url:
        handlers.append(urllib.request.ProxyHandler(
            dict(policy.proxy_map())))
    return urllib.request.build_opener(*handlers)


def read_bounded(
    response: object,
    limit: int,
    *,
    policy: MCPHTTPPolicy,
) -> bytes:
    bounded = getattr(response, "read_bounded", None)
    try:
        raw = (
            bytes(bounded(limit))
            if callable(bounded) else bytes(getattr(response, "read")())
        )
    except urllib.error.HTTPError:
        raise
    policy.validate_response_size(len(raw))
    return raw


def _domain_allowed(domain: str, patterns: Sequence[str]) -> bool:
    return any(_domain_matches(domain, pattern) for pattern in patterns)


def _domain_matches(domain: str, pattern: str) -> bool:
    normalized = str(pattern or "").strip().lower().rstrip(".")
    if normalized.startswith("*."):
        suffix = normalized[2:]
        return domain == suffix or domain.endswith("." + suffix)
    return domain == normalized


def _is_ip_literal(domain: str) -> bool:
    try:
        ipaddress.ip_address(domain)
        return True
    except ValueError:
        return False


__all__ = [
    "MCPHTTPPolicy",
    "MCPHTTPPolicyError",
    "build_http_opener",
    "read_bounded",
]
