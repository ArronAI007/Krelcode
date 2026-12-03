"""Gateway stage, failure, governance and MCP protocol observations."""

from __future__ import annotations

from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


def _text(value: object) -> str:
    return str(value or "").strip()


def _float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(str(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0


def _optional_ms(start: float, end: float) -> float | None:
    if start <= 0 or end <= 0 or end < start:
        return None
    return (end - start) * 1000.0


class GatewayFailureOrigin(str, Enum):
    COMPLETED = "completed"
    ADMISSION = "admission"
    AUTHENTICATION = "authentication"
    POLICY = "policy"
    ROUTING = "routing"
    UPSTREAM_CONNECT = "upstream_connect"
    UPSTREAM_HTTP = "upstream_http"
    UPSTREAM_STREAM = "upstream_stream"
    CLIENT_CANCEL = "client_cancel"
    GATEWAY_ADAPTER = "gateway_adapter"
    UNKNOWN = "unknown"


class GatewayDecisionStage(str, Enum):
    AUTHENTICATION = "authentication"
    POLICY = "policy"
    QUOTA = "quota"
    ROUTING = "routing"
    DEPENDENCY = "dependency"
    PROTOCOL = "protocol"


class MCPTrafficClass(str, Enum):
    TOOL = "tool"
    CONTROL = "control"
    RETRIEVAL = "retrieval"
    PROMPT = "prompt"
    NOTIFICATION = "notification"


class GatewayDeploymentMode(str, Enum):
    LOCAL = "local"
    NETWORK = "network"


@dataclass(frozen=True)
class GatewayStageDurations:
    gateway_pre_upstream_ms: float | None = None
    upstream_headers_wait_ms: float | None = None
    headers_to_first_byte_ms: float | None = None
    first_byte_to_generation_ms: float | None = None
    generation_ms: float | None = None
    post_generation_ms: float | None = None

    def to_dict(self) -> dict[str, float | None]:
        return {
            "gateway_pre_upstream_ms": self.gateway_pre_upstream_ms,
            "upstream_headers_wait_ms": self.upstream_headers_wait_ms,
            "headers_to_first_byte_ms": self.headers_to_first_byte_ms,
            "first_byte_to_generation_ms": (
                self.first_byte_to_generation_ms),
            "generation_ms": self.generation_ms,
            "post_generation_ms": self.post_generation_ms,
        }


@dataclass(frozen=True)
class GatewayDecisionObservation:
    stage: GatewayDecisionStage | str
    result: str
    action: str
    reason_code: str = ""
    layer: str = ""
    provider: str = ""
    model: str = ""
    route_id: str = ""
    observed_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "stage", GatewayDecisionStage(self.stage))
        for name in (
            "result", "action", "reason_code", "layer", "provider",
            "model", "route_id",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(
            self, "observed_at", _float(self.observed_at))

    def to_dict(self) -> dict[str, object]:
        return {
            "stage": GatewayDecisionStage(self.stage).value,
            "result": self.result,
            "action": self.action,
            "reason_code": self.reason_code,
            "layer": self.layer,
            "provider": self.provider,
            "model": self.model,
            "route_id": self.route_id,
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class MCPCallObservation:
    server: str
    method: str
    traffic_class: MCPTrafficClass | str
    transport: str = ""
    protocol_version: str = ""
    direction: str = "client_to_server"
    outcome: str = "unknown"
    error_class: str = ""
    call_id: str = ""
    jsonrpc_id: str = ""
    tool_call_id: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    duration_ms: float = 0.0
    result_bytes: int = 0
    result_digest: str = ""
    retry_count: int = 0
    auth_result: str = ""
    policy_result: str = ""
    quota_result: str = ""
    audit_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "server", "method", "transport", "protocol_version", "direction",
            "outcome", "error_class", "call_id", "jsonrpc_id",
            "tool_call_id", "result_digest", "auth_result", "policy_result",
            "quota_result", "audit_id",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.server or not self.method:
            raise ValueError("MCPCallObservation 需要 server/method")
        object.__setattr__(
            self, "traffic_class", MCPTrafficClass(self.traffic_class))
        object.__setattr__(
            self, "call_id",
            _text(self.call_id) or f"mcp-call-{uuid.uuid4().hex[:16]}")
        for name in (
            "started_at", "finished_at", "duration_ms",
        ):
            object.__setattr__(
                self, name, _float(getattr(self, name)))
        for name in ("result_bytes", "retry_count"):
            object.__setattr__(
                self, name, _int(getattr(self, name)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "server": self.server,
            "method": self.method,
            "traffic_class": MCPTrafficClass(self.traffic_class).value,
            "transport": self.transport,
            "protocol_version": self.protocol_version,
            "direction": self.direction,
            "outcome": self.outcome,
            "error_class": self.error_class,
            "call_id": self.call_id,
            "jsonrpc_id": self.jsonrpc_id,
            "tool_call_id": self.tool_call_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "result_bytes": self.result_bytes,
            "result_digest": self.result_digest,
            "retry_count": self.retry_count,
            "auth_result": self.auth_result,
            "policy_result": self.policy_result,
            "quota_result": self.quota_result,
            "audit_id": self.audit_id,
            "metadata": dict(self.metadata),
        }


class MCPCallObserverPort(Protocol):
    def record_mcp_call(self, observation: MCPCallObservation) -> None: ...


@dataclass(frozen=True)
class GatewayDeploymentProfile:
    mode: GatewayDeploymentMode | str = GatewayDeploymentMode.LOCAL
    instance_count: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "mode", GatewayDeploymentMode(self.mode))
        object.__setattr__(
            self, "instance_count",
            _int(self.instance_count),
        )
        if (
            self.mode is GatewayDeploymentMode.NETWORK
            and self.instance_count <= 0
        ):
            raise ValueError("network gateway 需要 instance_count > 0")

    @property
    def external(self) -> bool:
        return self.mode is GatewayDeploymentMode.NETWORK


@dataclass(frozen=True)
class GatewayInfrastructureObservation:
    instance_id: str
    active_connections: int = 0
    idle_connections: int = 0
    connection_wait_ms: float = 0.0
    requests_running: int = 0
    outcome: str = "sampled"
    observed_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "instance_id", _text(self.instance_id))
        if not self.instance_id:
            raise ValueError("GatewayInfrastructureObservation 需要 instance_id")
        for name in (
            "active_connections", "idle_connections", "requests_running",
        ):
            object.__setattr__(
                self, name, _int(getattr(self, name)))
        for name in ("connection_wait_ms", "observed_at"):
            object.__setattr__(
                self, name, _float(getattr(self, name)))
        object.__setattr__(self, "outcome", _text(self.outcome))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "instance_id": self.instance_id,
            "active_connections": self.active_connections,
            "idle_connections": self.idle_connections,
            "connection_wait_ms": self.connection_wait_ms,
            "requests_running": self.requests_running,
            "outcome": self.outcome,
            "observed_at": self.observed_at,
            "metadata": dict(self.metadata),
        }


def mcp_traffic_class(method: str) -> MCPTrafficClass:
    normalized = _text(method)
    if normalized == "tools/call":
        return MCPTrafficClass.TOOL
    if normalized == "resources/read":
        return MCPTrafficClass.RETRIEVAL
    if normalized == "prompts/get":
        return MCPTrafficClass.PROMPT
    if normalized.startswith("notifications/"):
        return MCPTrafficClass.NOTIFICATION
    return MCPTrafficClass.CONTROL


def gateway_stage_durations(
    *,
    request_started_at: float,
    dispatch_at: float,
    response_headers_at: float,
    first_byte_at: float,
    first_generation_at: float,
    normal_finished_at: float,
    finished_at: float,
) -> GatewayStageDurations:
    return GatewayStageDurations(
        gateway_pre_upstream_ms=_optional_ms(
            request_started_at, dispatch_at),
        upstream_headers_wait_ms=_optional_ms(
            dispatch_at, response_headers_at),
        headers_to_first_byte_ms=_optional_ms(
            response_headers_at, first_byte_at),
        first_byte_to_generation_ms=_optional_ms(
            first_byte_at, first_generation_at),
        generation_ms=_optional_ms(
            first_generation_at, normal_finished_at),
        post_generation_ms=_optional_ms(
            normal_finished_at, finished_at),
    )


def attempt_failure_origin(
    attempt: GatewayAttemptMetrics,
) -> GatewayFailureOrigin:
    if attempt.outcome == "completed":
        return GatewayFailureOrigin.COMPLETED
    termination = str(attempt.termination or "").lower()
    if "cancel" in termination:
        return GatewayFailureOrigin.CLIENT_CANCEL
    if attempt.outcome == "denied":
        return GatewayFailureOrigin.ADMISSION
    if attempt.upstream_http_status >= 400:
        return GatewayFailureOrigin.UPSTREAM_HTTP
    if attempt.response_headers_at > 0:
        return GatewayFailureOrigin.UPSTREAM_STREAM
    if attempt.first_byte_at > 0 or attempt.emitted:
        return GatewayFailureOrigin.UPSTREAM_STREAM
    if "http" in str(attempt.error_type or "").lower():
        return GatewayFailureOrigin.UPSTREAM_HTTP
    if (
        attempt.response_headers_at <= 0
        and attempt.first_byte_at <= 0
        and attempt.finished_at > 0
    ):
        return GatewayFailureOrigin.UPSTREAM_CONNECT
    if attempt.error_type:
        return GatewayFailureOrigin.GATEWAY_ADAPTER
    return GatewayFailureOrigin.UNKNOWN


__all__ = [
    "GatewayDecisionObservation",
    "GatewayDecisionStage",
    "GatewayDeploymentMode",
    "GatewayDeploymentProfile",
    "GatewayFailureOrigin",
    "GatewayInfrastructureObservation",
    "GatewayStageDurations",
    "MCPCallObservation",
    "MCPCallObserverPort",
    "MCPTrafficClass",
    "attempt_failure_origin",
    "gateway_stage_durations",
    "mcp_traffic_class",
]
