"""Explicit, fail-closed contracts for future MCP protocol bridging."""

from __future__ import annotations

import pytest

from krelcode.contracts.mcp_bridge import (
    MCPBridgeCapability,
    MCPBridgeDirection,
    MCPBridgePolicy,
    MCPBridgeSessionMode,
    MCPBridgeSupportStatus,
)
from krelcode.gateway.mcp_bridge import (
    bridge_conformance,
    rebuild_upstream_headers,
)


def test_bridge_is_not_configured_or_implemented_implicitly():
    disabled = MCPBridgePolicy()
    assert all(
        item.status is MCPBridgeSupportStatus.NOT_CONFIGURED
        for item in bridge_conformance(disabled)
    )

    requested = MCPBridgePolicy(enabled=True)
    matrix = {
        item.capability: item
        for item in bridge_conformance(requested)
    }
    assert matrix[MCPBridgeCapability.TOOLS_LIST].status is (
        MCPBridgeSupportStatus.NOT_IMPLEMENTED)
    assert matrix[MCPBridgeCapability.TOOLS_CALL].status is (
        MCPBridgeSupportStatus.NOT_IMPLEMENTED)
    assert matrix[MCPBridgeCapability.TASKS].status is (
        MCPBridgeSupportStatus.UNSUPPORTED)


def test_bridge_direction_and_capabilities_must_be_explicit():
    with pytest.raises(ValueError, match="legacy-to-modern"):
        MCPBridgePolicy(
            enabled=True,
            direction=MCPBridgeDirection.LEGACY_TO_MODERN,
        )
    with pytest.raises(ValueError, match="tools/list"):
        MCPBridgePolicy(
            enabled=True,
            capabilities=(MCPBridgeCapability.TASKS,),
        )
    with pytest.raises(ValueError, match="upstream_session_ttl_seconds"):
        MCPBridgePolicy(
            enabled=True,
            session_mode=MCPBridgeSessionMode.PERSISTENT,
        )


def test_upstream_headers_are_rebuilt_without_transport_state():
    policy = MCPBridgePolicy(
        enabled=True,
        forward_header_names=(
            "traceparent",
            "x-request-id",
            "cookie",
            "mcp-session-id",
            "authorization",
            "x-internal-route",
        ),
    )
    headers = rebuild_upstream_headers(
        policy,
        {
            "Traceparent": "00-abc-def-01",
            "X-Request-ID": "req-1",
            "Cookie": "session=downstream-secret",
            "Mcp-Session-Id": "downstream-session",
            "Authorization": "Bearer downstream-secret",
            "X-Internal-Route": "tenant-a",
            "Content-Type": "application/vnd.evil",
        },
        upstream_protocol_version="2025-03-26",
    )
    assert headers["Accept"] == "application/json, text/event-stream"
    assert headers["Content-Type"] == "application/json"
    assert headers["MCP-Protocol-Version"] == "2025-03-26"
    assert headers["Traceparent"] == "00-abc-def-01"
    assert headers["X-Request-ID"] == "req-1"
    assert not {
        "Cookie",
        "Mcp-Session-Id",
        "Authorization",
        "X-Internal-Route",
    } & set(headers)


def test_delegated_authorization_is_generated_from_explicit_input():
    policy = MCPBridgePolicy(
        enabled=True,
        authorization_mode="delegated",
    )
    headers = rebuild_upstream_headers(
        policy,
        {"Authorization": "Bearer downstream"},
        upstream_protocol_version="2025-03-26",
        authorization_value="upstream-token",
    )
    assert headers["Authorization"] == "Bearer upstream-token"
    with pytest.raises(ValueError, match="上游凭据"):
        rebuild_upstream_headers(
            policy,
            {},
            upstream_protocol_version="2025-03-26",
        )


def test_header_reconstruction_rejects_control_characters():
    policy = MCPBridgePolicy(
        enabled=True,
        forward_header_names=("traceparent",),
    )
    with pytest.raises(ValueError, match="控制字符"):
        rebuild_upstream_headers(
            policy,
            {"Traceparent": "00-abc\r\nX-Injected: true"},
            upstream_protocol_version="2025-03-26",
        )
