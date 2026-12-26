"""Gateway stage, governance decision, MCP and deployment observability."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from krelcode.contracts.gateway_decision import GatewayDecision, GatewayLayer
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_request import GatewayContext, GatewayCorrelation, MCPGatewayRequest
from krelcode.contracts.gateway_diagnostics import (
    GatewayDecisionStage,
    GatewayDeploymentMode,
    GatewayDeploymentProfile,
    GatewayFailureOrigin,
    GatewayInfrastructureObservation,
    MCPTrafficClass,
)
from krelcode.scheduling.gateway.attempt_diagnostics import attempt_failure_origin, attempt_stage_durations, gateway_decision_observation
from krelcode.scheduling.gateway.mcp import MCPGateway
from krelcode.scheduling.gateway.metric_export import attempt_labels
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.execution.mcp.client import MCPClient, MCPServerConfig
from krelcode.observability.metric_export import InMemoryMetricExporter


def _attempt(
    *,
    outcome: str = "error",
    upstream_http_status: int = 500,
) -> GatewayAttemptMetrics:
    return GatewayAttemptMetrics(
        correlation=GatewayCorrelation(
            request_id="request-1",
            call_id="call-1",
            task_id="task-1",
        ),
        request_reservation_id="reservation-1",
        attempt_id="attempt-1",
        attempt_index=0,
        requested_model="logical",
        provider="provider",
        model="model",
        adapter_version="v1",
        usage_source="provider",
        outcome=outcome,
        settlement_status="settled",
        started_at=10.1,
        request_started_at=10.0,
        response_headers_at=10.3,
        first_byte_at=10.5,
        first_generation_at=10.6,
        normal_finished_at=11.1,
        finished_at=11.15,
        output_tokens=2,
        provider_request_id="provider-request-1",
        upstream_http_status=upstream_http_status,
    )


def test_attempt_stage_and_failure_origin_metrics() -> None:
    exporter = InMemoryMetricExporter()
    metrics = InMemoryGatewayMetrics(metric_exporter=exporter)
    attempt = _attempt()

    stages = attempt_stage_durations(attempt)
    metrics.record_attempt(attempt)

    assert round(stages.gateway_pre_upstream_ms or 0.0) == 100
    assert round(stages.upstream_headers_wait_ms or 0.0) == 200
    assert round(stages.headers_to_first_byte_ms or 0.0) == 200
    assert round(stages.first_byte_to_generation_ms or 0.0) == 100
    assert round(stages.generation_ms or 0.0) == 500
    assert round(stages.post_generation_ms or 0.0) == 50
    assert attempt_failure_origin(attempt) is (
        GatewayFailureOrigin.UPSTREAM_HTTP)
    connect_failure = replace(
        attempt,
        upstream_http_status=0,
        response_headers_at=0,
        first_byte_at=0,
        first_generation_at=0,
        normal_finished_at=0,
    )
    assert attempt_failure_origin(connect_failure) is (
        GatewayFailureOrigin.UPSTREAM_CONNECT)
    assert round(exporter.histogram_values(
        "krelcode.scheduling.gateway.stage.gateway_pre_upstream")[0]) == 100
    failure_labels = {
        **attempt_labels(attempt),
        "failure_origin": "upstream_http",
    }
    assert exporter.counter_value(
        "krelcode.scheduling.gateway.failures", failure_labels) == 1


def test_gateway_decision_metric_mapping() -> None:
    observation = gateway_decision_observation(
        GatewayLayer.LLM,
        "llm.identity_deny",
        GatewayDecision(
            layer=GatewayLayer.LLM,
            allowed=False,
            reason="identity mismatch",
        ),
    )
    assert observation is not None
    assert observation.stage is GatewayDecisionStage.AUTHENTICATION
    assert observation.result == "deny"
    assert observation.reason_code == "identity"


class _FakeMCPTransport:
    kind = "memory"

    def __init__(self) -> None:
        self.alive = True
        self._emit = None

    async def connect(self, on_message, on_disconnect) -> None:
        del on_disconnect
        self._emit = on_message

    async def send(self, payload) -> None:
        method = str(payload.get("method") or "")
        rid = payload.get("id")
        result: object = {}
        if method == "initialize":
            result = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "fake"},
            }
        elif method == "tools/list":
            result = {"tools": []}
        elif method == "tools/call":
            result = {"content": []}
        elif method == "resources/read":
            result = {"contents": []}
        if rid is not None and self._emit is not None:
            asyncio.get_running_loop().call_soon(
                self._emit,
                {"jsonrpc": "2.0", "id": rid, "result": result},
            )

    async def close(self) -> None:
        self.alive = False


def test_mcp_observer_separates_tool_and_control_plane() -> None:
    transport = _FakeMCPTransport()
    exporter = InMemoryMetricExporter()
    metrics = InMemoryGatewayMetrics(metric_exporter=exporter)
    client = MCPClient(
        MCPServerConfig(name="fake"),
        transport=transport,
        call_observer=metrics,
    )

    async def scenario() -> None:
        await client.start()
        await client.list_tools()
        await client.call_tool("echo", {})
        await client.read_resource("fake://item")
        transport._emit({
            "jsonrpc": "2.0",
            "method": "notifications/tools/list_changed",
            "params": {},
        })
        await asyncio.sleep(0)
        await client.close()

    asyncio.run(scenario())
    by_method = {
        item.method: item for item in metrics.mcp_calls
    }

    assert by_method["initialize"].traffic_class is MCPTrafficClass.CONTROL
    assert by_method["notifications/initialized"].traffic_class is (
        MCPTrafficClass.NOTIFICATION)
    assert by_method["tools/list"].traffic_class is MCPTrafficClass.CONTROL
    assert by_method["tools/call"].traffic_class is MCPTrafficClass.TOOL
    assert by_method["resources/read"].traffic_class is (
        MCPTrafficClass.RETRIEVAL)
    assert by_method["tools/call"].result_digest
    assert any(
        item.method == "notifications/tools/list_changed"
        and item.direction == "server_notification"
        for item in metrics.mcp_calls
    )
    assert any(
        item.name == "krelcode.execution.mcp.calls"
        and item.labels.get("method") == "tools/call"
        and item.labels.get("traffic_class") == "tool"
        for item in exporter.observations
    )


class _DenySupervisor:
    clients = {}

    async def authorize(self, _name: str) -> None:
        return None

    def status(self):
        return ()

    def gateway_execution_token(self, _name: str) -> str:
        return ""


def test_mcp_gateway_records_policy_decision() -> None:
    exporter = InMemoryMetricExporter()
    metrics = InMemoryGatewayMetrics(metric_exporter=exporter)
    gateway = MCPGateway(
        _DenySupervisor(),
        metrics=metrics,
        allowed_tools=("blocked",),
        tool_policy=lambda _request: False,
    )
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=GatewayContext(request_id="request-1"),
        server="fake",
        tool="blocked",
    )))

    assert result.allowed is False
    decision = metrics.decisions[-1]
    assert decision.stage is GatewayDecisionStage.POLICY
    assert decision.result == "deny"
    assert any(
        item.name == "krelcode.scheduling.gateway.decisions"
        and item.labels.get("stage") == "policy"
        and item.labels.get("result") == "deny"
        for item in exporter.observations
    )


def test_network_gateway_infrastructure_metrics_are_gated() -> None:
    local = InMemoryGatewayMetrics()
    local.record_infrastructure(GatewayInfrastructureObservation(
        instance_id="gw-local",
        active_connections=2,
    ))
    assert local.infrastructure == []

    network = InMemoryGatewayMetrics(deployment=GatewayDeploymentProfile(
        mode=GatewayDeploymentMode.NETWORK,
        instance_count=1,
    ))
    network.record_infrastructure(GatewayInfrastructureObservation(
        instance_id="gw-1",
        active_connections=2,
        connection_wait_ms=5,
    ))
    assert len(network.infrastructure) == 1
