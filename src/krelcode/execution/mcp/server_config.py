"""MCP server configuration model and transport selection."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Optional

from krelcode.contracts.environment_models import SecretReference
from .http_connector import UrllibHTTPConnector
from .http_policy import (
    MCPHTTPPolicy,
    MCPHTTPPolicyError,
    read_bounded,
)
from .transport import MCPError, MCPTransport


TRANSPORT_STREAMABLE = "streamable-http"
TRANSPORT_SSE = "sse"


@dataclass(frozen=True)
class MCPServerConfig:
    name: str
    # stdio 传输
    command: Optional[str] = None
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict, repr=False)
    # HTTP 传输（url 优先于 command）
    url: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict, repr=False)
    oauth: Dict[str, Any] = field(default_factory=dict, repr=False)
    # "streamable-http"（默认，2025-06-18 规范）或 "sse"（旧 2024-11-05 规范）
    transport: Optional[str] = None
    # streamable-http GET 监听流重连（0 = 不重连）
    listener_retries: int = 3
    listener_retry_delay: float = 1.0
    # 通用
    timeout: float = 30.0
    # Task-scoped stdio runtime
    lifecycle: str = "global"
    environment_template: str = ""
    idle_ttl_seconds: float = 300.0
    max_instances: int = 1
    required_features: tuple[str, ...] = ()
    workspace_access: str = "read_write"
    allowed_read_roots: tuple[str, ...] = ()
    health_probe_tool: str = ""
    health_probe_read_only: bool = False
    health_probe_arguments: Dict[str, Any] = field(
        default_factory=dict, repr=False)
    health_probe_ttl_seconds: float = 300.0
    health_probe_timeout_seconds: float = 15.0
    source: str = "config"
    source_path: str = ""
    owner: str = ""
    plugin_name: str = ""
    plugin_version: str = ""
    declared_version: str = "1"
    config_revision: str = ""
    egress_proxy_url: str = field(default="", repr=False)
    egress_allowed_domains: tuple[str, ...] = ()
    require_egress_proxy: bool = False
    max_request_bytes: int = 8 * 1024 * 1024
    max_response_bytes: int = 16 * 1024 * 1024
    max_sse_event_bytes: int = 4 * 1024 * 1024
    max_sse_buffer_bytes: int = 8 * 1024 * 1024
    max_sse_event_lines: int = 100_000
    max_sse_parse_seconds: float = 300.0
    secret_references: tuple[SecretReference, ...] = ()
    resolved_secrets: tuple[str, ...] = field(
        default_factory=tuple, repr=False)

    def __post_init__(self) -> None:
        lifecycle = str(self.lifecycle or "global").strip().lower()
        if lifecycle not in {"global", "task"}:
            raise ValueError("MCP lifecycle 必须是 global 或 task")
        object.__setattr__(self, "lifecycle", lifecycle)
        object.__setattr__(
            self,
            "environment_template",
            str(self.environment_template or "").strip().lower(),
        )
        object.__setattr__(
            self,
            "idle_ttl_seconds",
            max(1.0, float(self.idle_ttl_seconds)),
        )
        object.__setattr__(
            self, "max_instances", max(1, int(self.max_instances)))
        object.__setattr__(
            self,
            "required_features",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.required_features
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "allowed_read_roots",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.allowed_read_roots
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "health_probe_tool",
            str(self.health_probe_tool or "").strip(),
        )
        object.__setattr__(
            self,
            "health_probe_read_only",
            bool(self.health_probe_read_only),
        )
        object.__setattr__(
            self,
            "health_probe_arguments",
            MappingProxyType(dict(self.health_probe_arguments)),
        )
        object.__setattr__(
            self,
            "health_probe_ttl_seconds",
            max(1.0, float(self.health_probe_ttl_seconds)),
        )
        object.__setattr__(
            self,
            "health_probe_timeout_seconds",
            max(0.1, float(self.health_probe_timeout_seconds)),
        )
        for name in (
            "source",
            "source_path",
            "owner",
            "plugin_name",
            "plugin_version",
            "declared_version",
            "config_revision",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "egress_allowed_domains",
            tuple(dict.fromkeys(
                str(item).strip().lower().rstrip(".")
                for item in self.egress_allowed_domains
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "require_egress_proxy", bool(self.require_egress_proxy))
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
        object.__setattr__(
            self, "secret_references", tuple(self.secret_references))
        object.__setattr__(
            self, "resolved_secrets", tuple(self.resolved_secrets))
        workspace_access = str(
            self.workspace_access or "read_write").strip().lower()
        if workspace_access not in {"read_only", "read_write"}:
            raise ValueError(
                "MCP workspace_access 必须是 read_only 或 read_write")
        object.__setattr__(self, "workspace_access", workspace_access)

    def http_policy(self) -> MCPHTTPPolicy:
        return MCPHTTPPolicy(
            proxy_url=self.egress_proxy_url,
            allowed_domains=self.egress_allowed_domains,
            require_proxy=self.require_egress_proxy,
            max_request_bytes=self.max_request_bytes,
            max_response_bytes=self.max_response_bytes,
            max_sse_event_bytes=self.max_sse_event_bytes,
            max_sse_buffer_bytes=self.max_sse_buffer_bytes,
            max_sse_event_lines=self.max_sse_event_lines,
            max_sse_parse_seconds=self.max_sse_parse_seconds,
        )

    def create_transport(self) -> MCPTransport:
        # 传输实现只在真正建连时导入：启动阶段只用到配置对象
        from .sse_transport import SSETransport
        from .stdio_transport import StdioTransport
        from .streamable import StreamableHTTPTransport

        if self.url:
            policy = self.http_policy()
            kind = (self.transport or TRANSPORT_STREAMABLE).lower()
            if kind in (
                "streamable-http", "http", "streamable", "auto",
            ):
                return StreamableHTTPTransport(
                    self.url, self.headers, self.timeout,
                    listener_retries=self.listener_retries,
                    listener_retry_delay=self.listener_retry_delay,
                    policy=policy,
                )
            if kind == TRANSPORT_SSE:
                return SSETransport(
                    self.url, self.headers, self.timeout, policy=policy)
            raise MCPError(
                f"MCP 服务器 {self.name!r} 未知 transport: {self.transport!r}"
                "（可选: streamable-http, http, streamable, auto, sse）")
        if self.command:
            return StdioTransport(self.command, self.args, self.env)
        raise MCPError(f"MCP 服务器 {self.name!r} 配置缺少 url 或 command")


def policy_oauth_request(
    policy: MCPHTTPPolicy,
) -> Callable[
    [str, str, Dict[str, str], Optional[bytes], float],
    tuple[int, Dict[str, str], bytes],
]:
    connector = UrllibHTTPConnector(policy)

    def request(
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> tuple[int, Dict[str, str], bytes]:
        response = connector.request(method, url, headers, body, timeout)
        try:
            try:
                raw = read_bounded(
                    response,
                    policy.max_response_bytes,
                    policy=policy,
                )
            except MCPHTTPPolicyError as exc:
                raise MCPError(str(exc)) from exc
            return response.status, dict(response.headers), raw
        finally:
            response.close()

    return request


__all__ = [
    "MCPServerConfig",
    "TRANSPORT_SSE",
    "TRANSPORT_STREAMABLE",
    "policy_oauth_request",
]
