"""Explicit contracts for optional MCP protocol bridging."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class MCPBridgeDirection(str, Enum):
    MODERN_TO_LEGACY = "modern_to_legacy"
    LEGACY_TO_MODERN = "legacy_to_modern"


class MCPBridgeCapability(str, Enum):
    TOOLS_LIST = "tools/list"
    TOOLS_CALL = "tools/call"
    RESOURCES_LIST = "resources/list"
    RESOURCES_READ = "resources/read"
    PROMPTS_LIST = "prompts/list"
    PROMPTS_GET = "prompts/get"
    TASKS = "tasks"
    SUBSCRIPTIONS = "subscriptions"
    SERVER_REQUESTS = "server_requests"


class MCPBridgeSessionMode(str, Enum):
    ONE_SHOT = "one_shot"
    PERSISTENT = "persistent"


class MCPBridgeSupportStatus(str, Enum):
    NOT_CONFIGURED = "not_configured"
    NOT_IMPLEMENTED = "not_implemented"
    UNSUPPORTED = "unsupported"
    SUPPORTED = "supported"


_V1_CAPABILITIES = frozenset({
    MCPBridgeCapability.TOOLS_LIST,
    MCPBridgeCapability.TOOLS_CALL,
})


@dataclass(frozen=True)
class MCPBridgePolicy:
    enabled: bool = False
    direction: MCPBridgeDirection | str = (
        MCPBridgeDirection.MODERN_TO_LEGACY)
    capabilities: tuple[MCPBridgeCapability | str, ...] = (
        MCPBridgeCapability.TOOLS_LIST,
        MCPBridgeCapability.TOOLS_CALL,
    )
    session_mode: MCPBridgeSessionMode | str = (
        MCPBridgeSessionMode.ONE_SHOT)
    forward_header_names: tuple[str, ...] = ()
    authorization_mode: str = "upstream_managed"
    max_handshake_seconds: float = 30.0
    upstream_session_ttl_seconds: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object] | None,
    ) -> "MCPBridgePolicy":
        value = dict(raw or {})
        capabilities = value.get("capabilities") or ()
        if isinstance(capabilities, str):
            capabilities = (capabilities,)
        if not isinstance(capabilities, (list, tuple, set, frozenset)):
            raise ValueError("bridge.capabilities 必须是数组")
        headers = value.get("forward_header_names") or ()
        if isinstance(headers, str):
            headers = (headers,)
        if not isinstance(headers, (list, tuple, set, frozenset)):
            raise ValueError("bridge.forward_header_names 必须是数组")
        return cls(
            enabled=bool(value.get("enabled", False)),
            direction=str(
                value.get("direction") or "modern_to_legacy"),
            capabilities=tuple(capabilities) or (
                MCPBridgeCapability.TOOLS_LIST,
                MCPBridgeCapability.TOOLS_CALL,
            ),
            session_mode=str(value.get("session_mode") or "one_shot"),
            forward_header_names=tuple(str(item) for item in headers),
            authorization_mode=str(
                value.get("authorization_mode") or "upstream_managed"),
            max_handshake_seconds=float(
                str(value.get("max_handshake_seconds", 30.0))),
            upstream_session_ttl_seconds=float(
                str(value.get("upstream_session_ttl_seconds", 0.0))),
            metadata={
                key: item for key, item in value.items()
                if key not in {
                    "enabled", "direction", "capabilities",
                    "session_mode", "forward_header_names",
                    "authorization_mode", "max_handshake_seconds",
                    "upstream_session_ttl_seconds",
                }
            },
        )

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "enabled", bool(self.enabled))
        object.__setattr__(
            self, "direction", MCPBridgeDirection(self.direction))
        object.__setattr__(
            self,
            "capabilities",
            tuple(dict.fromkeys(
                MCPBridgeCapability(item)
                for item in self.capabilities
            )),
        )
        object.__setattr__(
            self, "session_mode", MCPBridgeSessionMode(self.session_mode))
        object.__setattr__(
            self,
            "forward_header_names",
            tuple(dict.fromkeys(
                str(item).strip().lower()
                for item in self.forward_header_names
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "authorization_mode",
            str(self.authorization_mode or "upstream_managed").strip(),
        )
        if self.authorization_mode not in {
            "upstream_managed", "delegated",
        }:
            raise ValueError(
                "bridge authorization_mode 必须是 "
                "upstream_managed 或 delegated")
        object.__setattr__(
            self,
            "max_handshake_seconds",
            max(0.1, float(self.max_handshake_seconds)),
        )
        object.__setattr__(
            self,
            "upstream_session_ttl_seconds",
            max(0.0, float(self.upstream_session_ttl_seconds)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        if not self.enabled:
            return
        if self.direction is MCPBridgeDirection.LEGACY_TO_MODERN:
            raise ValueError(
                "legacy-to-modern MCP bridge 未声明支持")
        unsupported = set(self.capabilities) - _V1_CAPABILITIES
        if unsupported:
            raise ValueError(
                "当前 bridge 契约仅允许 tools/list 与 tools/call: "
                + ", ".join(sorted(
                    MCPBridgeCapability(item).value
                    for item in unsupported
                )))
        if (
            self.session_mode is MCPBridgeSessionMode.PERSISTENT
            and self.upstream_session_ttl_seconds <= 0
        ):
            raise ValueError(
                "persistent bridge 必须配置 upstream_session_ttl_seconds")

    def to_dict(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "direction": MCPBridgeDirection(self.direction).value,
            "capabilities": [
                MCPBridgeCapability(item).value
                for item in self.capabilities
            ],
            "session_mode": MCPBridgeSessionMode(self.session_mode).value,
            "forward_header_names": list(self.forward_header_names),
            "authorization_mode": self.authorization_mode,
            "max_handshake_seconds": self.max_handshake_seconds,
            "upstream_session_ttl_seconds": (
                self.upstream_session_ttl_seconds),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class MCPBridgeConformanceEntry:
    direction: MCPBridgeDirection | str
    capability: MCPBridgeCapability | str
    status: MCPBridgeSupportStatus | str
    detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "direction", MCPBridgeDirection(self.direction))
        object.__setattr__(
            self, "capability", MCPBridgeCapability(self.capability))
        object.__setattr__(
            self, "status", MCPBridgeSupportStatus(self.status))
        object.__setattr__(
            self, "detail", str(self.detail or "").strip())

    def to_dict(self) -> dict[str, str]:
        return {
            "direction": MCPBridgeDirection(self.direction).value,
            "capability": MCPBridgeCapability(self.capability).value,
            "status": MCPBridgeSupportStatus(self.status).value,
            "detail": self.detail,
        }


__all__ = [
    "MCPBridgeCapability",
    "MCPBridgeConformanceEntry",
    "MCPBridgeDirection",
    "MCPBridgePolicy",
    "MCPBridgeSessionMode",
    "MCPBridgeSupportStatus",
]
