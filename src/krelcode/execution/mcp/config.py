"""MCP server configuration parsing and content-light metadata rows."""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Sequence

from krelcode.contracts.environment_models import SecretDelivery
from .server_config import MCPServerConfig
from .secrets import resolve_mcp_secrets


_ENV_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _as_float(value: object, default: float) -> float:
    if isinstance(value, (int, float, str)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
    return default


def _as_int(value: object, default: int) -> int:
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    return default


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_VARIABLE.sub(
            lambda match: os.environ.get(match.group(1), ""), value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_expand_env(item) for item in value)
    if isinstance(value, dict):
        return {str(key): _expand_env(item) for key, item in value.items()}
    return value


def secret_reference_rows(
    cfg: MCPServerConfig,
) -> List[Dict[str, str]]:
    return [
        {
            "name": item.name,
            "reference": item.reference,
            "delivery": SecretDelivery(item.delivery).value,
        }
        for item in cfg.secret_references
    ]


def http_limit_rows(cfg: MCPServerConfig) -> Dict[str, object]:
    return {
        "max_request_bytes": cfg.max_request_bytes,
        "max_response_bytes": cfg.max_response_bytes,
        "max_sse_event_bytes": cfg.max_sse_event_bytes,
        "max_sse_buffer_bytes": cfg.max_sse_buffer_bytes,
        "max_sse_event_lines": cfg.max_sse_event_lines,
        "max_sse_parse_seconds": cfg.max_sse_parse_seconds,
    }


def config_from_spec(
    name: str,
    spec: Any,
    *,
    default_egress_proxy_url: str = "",
    default_egress_allowed_domains: Sequence[str] = (),
    require_egress_proxy: bool = False,
    require_secret_refs: bool = False,
) -> Optional[MCPServerConfig]:
    """TOML [mcp_servers.<name>] → MCPServerConfig；非法配置返回 None。"""
    if not isinstance(spec, dict):
        return None
    command = spec.get("command")
    url = spec.get("url")
    if not command and not url:
        return None
    runtime = spec.get("runtime")
    runtime = runtime if isinstance(runtime, dict) else {}
    required_features = (
        runtime.get("required_features")
        or spec.get("required_features")
        or ()
    )
    if isinstance(required_features, str):
        required_features = (required_features,)
    elif not isinstance(required_features, (list, tuple, set)):
        required_features = ()
    allowed_read_roots = (
        runtime.get("allowed_read_roots")
        or spec.get("allowed_read_roots")
        or ()
    )
    if isinstance(allowed_read_roots, str):
        allowed_read_roots = (allowed_read_roots,)
    elif not isinstance(allowed_read_roots, (list, tuple, set)):
        allowed_read_roots = ()
    health_probe = spec.get("health_probe")
    health_probe = health_probe if isinstance(health_probe, dict) else {}
    probe_tool = (
        spec.get("health_probe_tool")
        or runtime.get("health_probe_tool")
        or health_probe.get("tool")
        or ""
    )
    probe_arguments = health_probe.get(
        "arguments", spec.get("health_probe_arguments", {}))
    probe_arguments = (
        dict(probe_arguments)
        if isinstance(probe_arguments, dict) else {}
    )
    source = str(
        spec.get("_source")
        or ("plugin" if spec.get("_plugin") else "project_config")
    ).strip()
    egress = spec.get("egress")
    egress = egress if isinstance(egress, dict) else {}
    http_limits = spec.get("http_limits")
    http_limits = http_limits if isinstance(http_limits, dict) else {}
    allowed_domains = (
        egress.get("allowed_domains")
        or spec.get("egress_allowed_domains")
        or default_egress_allowed_domains
        or ()
    )
    if isinstance(allowed_domains, str):
        allowed_domains = (allowed_domains,)
    elif not isinstance(allowed_domains, (list, tuple, set)):
        allowed_domains = ()
    raw_oauth = dict(_expand_env(spec.get("oauth") or {}))
    for secret_field in (
        "access_token",
        "refresh_token",
        "client_secret",
    ):
        env_field = f"{secret_field}_env"
        if raw_oauth.get(env_field) and not raw_oauth.get(secret_field):
            raw_oauth[secret_field] = (
                "secret://env/"
                + str(raw_oauth[env_field]).strip())
    (
        resolved_headers,
        resolved_oauth,
        resolved_proxy_url,
        secret_references,
        resolved_secrets,
    ) = resolve_mcp_secrets(
        _expand_env(spec.get("headers") or {}),
        raw_oauth,
        proxy_url=str(
            egress.get("proxy_url")
            or spec.get("egress_proxy_url")
            or default_egress_proxy_url
            or ""),
        require_references=require_secret_refs,
    )
    return MCPServerConfig(
        name=name,
        command=str(command) if command else None,
        args=[str(a) for a in spec.get("args", [])],
        env=dict(spec.get("env") or {}),
        url=str(url) if url else None,
        headers=resolved_headers,
        oauth=resolved_oauth,
        transport=spec.get("transport"),
        listener_retries=int(spec.get("listener_retries", 3)),
        listener_retry_delay=float(spec.get("listener_retry_delay", 1.0)),
        timeout=float(spec.get("timeout", 30.0)),
        lifecycle=str(
            spec.get("lifecycle") or runtime.get("lifecycle") or "global"),
        environment_template=str(
            spec.get("environment")
            or runtime.get("environment")
            or runtime.get("environment_template")
            or ""
        ),
        idle_ttl_seconds=float(
            spec.get("idle_ttl_seconds")
            or runtime.get("idle_ttl_seconds")
            or 300.0
        ),
        max_instances=int(
            spec.get("max_instances")
            or runtime.get("max_instances")
            or 1
        ),
        required_features=tuple(str(item) for item in required_features),
        workspace_access=str(
            runtime.get("workspace_access")
            or spec.get("workspace_access")
            or "read_write"
        ),
        allowed_read_roots=tuple(
            str(item) for item in allowed_read_roots),
        health_probe_tool=str(probe_tool),
        health_probe_read_only=bool(
            health_probe.get(
                "read_only",
                spec.get("health_probe_read_only", False),
            )
        ),
        health_probe_arguments=probe_arguments,
        health_probe_ttl_seconds=_as_float(
            health_probe.get(
                "ttl_seconds",
                spec.get("health_probe_ttl_seconds", 300.0),
            ),
            300.0,
        ),
        health_probe_timeout_seconds=_as_float(
            health_probe.get(
                "timeout_seconds",
                spec.get("health_probe_timeout_seconds", 15.0),
            ),
            15.0,
        ),
        source=source,
        source_path=str(spec.get("_source_path") or ""),
        owner=str(
            spec.get("owner")
            or spec.get("_plugin")
            or ("user" if source == "project_config" else "")),
        plugin_name=str(spec.get("_plugin") or ""),
        plugin_version=str(spec.get("_plugin_version") or ""),
        declared_version=str(
            spec.get("version")
            or spec.get("_plugin_version")
            or "1"),
        config_revision=str(spec.get("_config_revision") or ""),
        egress_proxy_url=resolved_proxy_url,
        egress_allowed_domains=tuple(
            str(item) for item in allowed_domains),
        require_egress_proxy=bool(
            require_egress_proxy
            or egress.get("require_proxy", False)
            or spec.get("require_egress_proxy", False)),
        max_request_bytes=_as_int(
            http_limits.get(
                "max_request_bytes",
                spec.get("max_request_bytes", 8 * 1024 * 1024),
            ),
            8 * 1024 * 1024,
        ),
        max_response_bytes=_as_int(
            http_limits.get(
                "max_response_bytes",
                spec.get("max_response_bytes", 16 * 1024 * 1024),
            ),
            16 * 1024 * 1024,
        ),
        max_sse_event_bytes=_as_int(
            http_limits.get(
                "max_sse_event_bytes",
                spec.get("max_sse_event_bytes", 4 * 1024 * 1024),
            ),
            4 * 1024 * 1024,
        ),
        max_sse_buffer_bytes=_as_int(
            http_limits.get(
                "max_sse_buffer_bytes",
                spec.get("max_sse_buffer_bytes", 8 * 1024 * 1024),
            ),
            8 * 1024 * 1024,
        ),
        max_sse_event_lines=_as_int(
            http_limits.get(
                "max_sse_event_lines",
                spec.get("max_sse_event_lines", 100_000),
            ),
            100_000,
        ),
        max_sse_parse_seconds=_as_float(
            http_limits.get(
                "max_sse_parse_seconds",
                spec.get("max_sse_parse_seconds", 300.0),
            ),
            300.0,
        ),
        secret_references=secret_references,
        resolved_secrets=resolved_secrets,
    )


__all__ = [
    "config_from_spec",
    "http_limit_rows",
    "secret_reference_rows",
]
