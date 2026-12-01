"""Pre-adapter MCP bridge conformance and header reconstruction."""

from __future__ import annotations

import re
from collections.abc import Mapping

from krelcode.contracts.mcp_bridge import (
    MCPBridgeCapability,
    MCPBridgeConformanceEntry,
    MCPBridgeDirection,
    MCPBridgePolicy,
    MCPBridgeSessionMode,
    MCPBridgeSupportStatus,
)


_BLOCKED_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "host",
    "connection",
    "content-length",
    "transfer-encoding",
    "mcp-session-id",
    "last-event-id",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-internal-route",
})
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def bridge_conformance(
    policy: MCPBridgePolicy,
    *,
    adapter_implemented: bool = False,
) -> tuple[MCPBridgeConformanceEntry, ...]:
    """Report the configured bridge matrix without inferring support."""
    entries: list[MCPBridgeConformanceEntry] = []
    selected = set(policy.capabilities)
    for capability in MCPBridgeCapability:
        if policy.direction is MCPBridgeDirection.LEGACY_TO_MODERN:
            status = MCPBridgeSupportStatus.UNSUPPORTED
            detail = "legacy-to-modern 方向未声明支持"
        elif not policy.enabled:
            status = MCPBridgeSupportStatus.NOT_CONFIGURED
            detail = "未配置桥接"
        elif capability not in selected:
            status = MCPBridgeSupportStatus.UNSUPPORTED
            detail = "能力未列入桥接配置"
        elif not adapter_implemented:
            status = MCPBridgeSupportStatus.NOT_IMPLEMENTED
            detail = "桥接契约已定义，但未安装桥接适配器"
        else:
            status = MCPBridgeSupportStatus.SUPPORTED
            detail = _supported_detail(policy)
        entries.append(MCPBridgeConformanceEntry(
            direction=policy.direction,
            capability=capability,
            status=status,
            detail=detail,
        ))
    return tuple(entries)


def rebuild_upstream_headers(
    policy: MCPBridgePolicy,
    downstream_headers: Mapping[str, str],
    *,
    upstream_protocol_version: str,
    authorization_value: str = "",
) -> dict[str, str]:
    """Rebuild one upstream request without forwarding transport state."""
    if not policy.enabled:
        raise ValueError("MCP bridge policy 未启用")
    if policy.direction is not MCPBridgeDirection.MODERN_TO_LEGACY:
        raise ValueError("仅支持 modern-to-legacy header 重建")
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": str(
            upstream_protocol_version or "").strip(),
    }
    allowed = set(policy.forward_header_names) - _BLOCKED_HEADERS
    for raw_name, raw_value in downstream_headers.items():
        name = str(raw_name or "").strip()
        normalized = name.lower()
        if (
            not name
            or normalized not in allowed
            or normalized in _BLOCKED_HEADERS
        ):
            continue
        value = str(raw_value or "")
        if not _HEADER_NAME.fullmatch(name) or _invalid_header_value(value):
            raise ValueError("MCP bridge header 含非法控制字符")
        headers[name] = value
    if policy.authorization_mode == "delegated":
        token = str(authorization_value or "").strip()
        if not token:
            raise ValueError(
                "MCP bridge delegated authorization 缺少上游凭据")
        if _invalid_header_value(token):
            raise ValueError(
                "MCP bridge authorization 含非法控制字符")
        headers["Authorization"] = (
            token if token.lower().startswith("bearer ") else
            f"Bearer {token}"
        )
    return headers


def bridge_header_policy_summary(
    policy: MCPBridgePolicy,
) -> dict[str, object]:
    return {
        "direction": MCPBridgeDirection(policy.direction).value,
        "session_mode": MCPBridgeSessionMode(policy.session_mode).value,
        "authorization_mode": policy.authorization_mode,
        "forwarded_header_names": sorted(
            set(policy.forward_header_names) - _BLOCKED_HEADERS),
        "blocked_header_names": sorted(_BLOCKED_HEADERS),
        "one_shot_handshake": (
            policy.session_mode is MCPBridgeSessionMode.ONE_SHOT),
    }


def _supported_detail(policy: MCPBridgePolicy) -> str:
    modes = {
        MCPBridgeSessionMode.ONE_SHOT: "单次上游握手",
        MCPBridgeSessionMode.PERSISTENT: "受控上游会话复用",
    }
    return modes[MCPBridgeSessionMode(policy.session_mode)]


def _invalid_header_value(value: str) -> bool:
    return "\r" in value or "\n" in value or "\x00" in value


__all__ = [
    "bridge_conformance",
    "bridge_header_policy_summary",
    "rebuild_upstream_headers",
]
