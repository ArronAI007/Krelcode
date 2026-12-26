"""MCP gateway tool ACL and quota isolation."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence

from krelcode.contracts.gateway_decision import GatewayLayer, TenantQuota
from krelcode.contracts.gateway_request import GatewayContext, MCPGatewayRequest
from krelcode.contracts.mcp_context import (
    CallerIdentity,
    MCPProtocolContext,
    MCPProtocolGeneration,
)
from krelcode.scheduling.gateway.audit import InMemoryGatewayAudit
from krelcode.scheduling.gateway.mcp import MCPGateway
from krelcode.scheduling.gateway.quota import InMemoryTenantQuota


class FakeClient:
    server_protocol_version = "2025-06-18"

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
    ) -> Mapping[str, object]:
        return {"name": name, "arguments": arguments, "isError": False}


class GatedClient(FakeClient):
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        gateway_token: str = "",
    ) -> Mapping[str, object]:
        if gateway_token != "gateway-secret":
            raise RuntimeError("gateway token required")
        return await super().call_tool(name, arguments)


class FakeSupervisor:
    def __init__(self) -> None:
        self.clients = {"github": FakeClient()}
        self.authorized: list[str] = []

    async def authorize(self, name: str) -> None:
        self.authorized.append(name)

    def status(self) -> Sequence[Mapping[str, object]]:
        return ({"name": "github", "alive": True},)


class MCPTaskClient(FakeClient):
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
    ) -> Mapping[str, object]:
        return {
            "name": name,
            "arguments": arguments,
            "taskId": "mcp-task-1",
            "status": "working",
            "expiresAt": 2_000_000_000,
        }


class MCPTaskSupervisor(FakeSupervisor):
    def __init__(self) -> None:
        self.clients = {"github": MCPTaskClient()}


class GatedSupervisor(FakeSupervisor):
    def __init__(self) -> None:
        self.clients = {"github": GatedClient()}

    def gateway_execution_token(self, name: str) -> str:
        assert name == "github"
        return "gateway-secret"


class CallerAuthenticator:
    async def authenticate(
        self,
        request: MCPGatewayRequest,
    ) -> CallerIdentity:
        if request.credential != "verified-token":
            raise PermissionError("invalid credential")
        return CallerIdentity(
            principal_id="alice",
            tenant_id="authenticated-tenant",
            auth_method="oidc",
            authenticated=True,
            claims_digest="claims-v1",
        )


def test_mcp_gateway_executes_allowed_tool_and_audits() -> None:
    gateway = MCPGateway(
        FakeSupervisor(),
        allowed_tools={"github": {"search"}},
    )
    request = MCPGatewayRequest(
        context=GatewayContext(request_id="req-1", tenant_id="tenant"),
        server="github",
        tool="search",
        arguments={"q": "krelcode"},
    )

    result = asyncio.run(gateway.execute(request))

    assert result.allowed
    assert result.succeeded
    assert result.audit_id.startswith("mcp-")
    assert isinstance(result.result, Mapping)


def test_mcp_task_handle_remains_separate_from_runtime_task() -> None:
    gateway = MCPGateway(
        MCPTaskSupervisor(),
        allowed_tools={"github": {"search"}},
    )
    request = MCPGatewayRequest(
        context=GatewayContext(
            request_id="req-task",
            tenant_id="tenant",
            task_id="runtime-task-1",
            tool_call_id="tool-call-1",
        ),
        server="github",
        tool="search",
    )
    result = asyncio.run(gateway.execute(request))
    assert result.task_handle is not None
    assert result.task_handle.task_handle_id == "mcp-task-1"
    assert result.task_handle.runtime_task_id == "runtime-task-1"
    assert result.task_handle.tool_invocation_id == "tool-call-1"
    assert result.task_handle.task_handle_is_business_task is False


def test_mcp_gateway_denies_unlisted_tool() -> None:
    gateway = MCPGateway(
        FakeSupervisor(),
        allowed_tools={"github": {"read_file"}},
    )
    request = MCPGatewayRequest(
        context=GatewayContext(request_id="req-1"),
        server="github",
        tool="delete_repo",
    )

    result = asyncio.run(gateway.execute(request))

    assert not result.allowed
    assert not result.succeeded
    assert "ACL" in result.reason


def test_mcp_request_quota_does_not_consume_llm_tokens() -> None:
    quota = InMemoryTenantQuota(TenantQuota(
        max_concurrent=1,
        max_requests_per_minute=10,
        max_tokens_per_minute=10,
    ))
    assert quota.reserve(
        "tenant", tokens=10, layer=GatewayLayer.LLM).allowed
    gateway = MCPGateway(FakeSupervisor(), quota=quota)

    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=GatewayContext(request_id="req-1", tenant_id="tenant"),
        server="github",
        tool="search",
    )))

    assert result.allowed
    assert quota.snapshot("tenant", layer=GatewayLayer.MCP)[
        "tokens_in_window"] == 0


def test_gateway_passes_enterprise_execution_lease() -> None:
    gateway = MCPGateway(GatedSupervisor())
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=GatewayContext(request_id="req-lease", tenant_id="tenant"),
        server="github",
        tool="search",
    )))

    assert result.allowed
    assert result.succeeded


def test_external_entry_authenticates_caller_and_builds_forwarding_plan() -> None:
    audit = InMemoryGatewayAudit()
    gateway = MCPGateway(
        FakeSupervisor(),
        allowed_tools={"github": {"search"}},
        caller_authenticator=CallerAuthenticator(),
        require_caller_auth=True,
        audit=audit,
    )
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=GatewayContext(
            request_id="req-auth",
            tenant_id="caller-supplied",
            principal_id="caller-supplied",
        ),
        server="github",
        tool="search",
        arguments={"q": "krelcode"},
        credential="verified-token",
    )))

    assert result.allowed
    assert result.metadata["caller_identity_digest"]
    plan = result.metadata["forwarding_plan"]
    assert isinstance(plan, dict)
    assert plan["caller_identity_digest"] == (
        result.metadata["caller_identity_digest"])
    assert plan["protocol_context_digest"]
    assert plan["request_digest"]
    assert plan["body_digest"]
    assert plan["validation_status"] == (
        "legacy_name_mirror_not_applicable")
    complete = next(
        item for item in audit.records if item.action == "mcp.complete")
    assert complete.correlation.tenant_id == "authenticated-tenant"
    assert complete.tenant_id == "authenticated-tenant"
    assert "verified-token" not in str(complete.as_dict())


def test_external_entry_without_authenticator_fails_closed() -> None:
    gateway = MCPGateway(
        FakeSupervisor(),
        allowed_tools={"github": {"search"}},
        require_caller_auth=True,
    )
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=GatewayContext(request_id="req-no-auth"),
        server="github",
        tool="search",
    )))

    assert not result.allowed
    assert "caller authenticator" in result.reason


def test_external_entry_rejects_failed_caller_authentication() -> None:
    gateway = MCPGateway(
        FakeSupervisor(),
        allowed_tools={"github": {"search"}},
        caller_authenticator=CallerAuthenticator(),
        require_caller_auth=True,
    )
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=GatewayContext(request_id="req-bad-auth"),
        server="github",
        tool="search",
        credential="invalid-token",
    )))

    assert not result.allowed
    assert "PermissionError" in result.reason


def test_modern_protocol_context_is_not_silently_bridged() -> None:
    gateway = MCPGateway(FakeSupervisor())
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=GatewayContext(request_id="req-modern"),
        server="github",
        tool="search",
        caller_identity=CallerIdentity(
            principal_id="alice",
            tenant_id="tenant",
            auth_method="oidc",
            authenticated=True,
        ),
        protocol_context=MCPProtocolContext(
            generation=MCPProtocolGeneration.MODERN,
            protocol_version="2026-07-28",
            method="tools/call",
        ),
    )))

    assert not result.allowed
    assert "Modern MCP" in result.reason


def test_protocol_metadata_must_match_negotiated_endpoint() -> None:
    gateway = MCPGateway(FakeSupervisor())
    result = asyncio.run(gateway.execute(MCPGatewayRequest(
        context=GatewayContext(request_id="req-protocol-mismatch"),
        server="github",
        tool="search",
        caller_identity=CallerIdentity(
            principal_id="alice",
            tenant_id="tenant",
            auth_method="oidc",
            authenticated=True,
        ),
        protocol_context=MCPProtocolContext(
            generation=MCPProtocolGeneration.LEGACY,
            protocol_version="2025-03-26",
            method="tools/call",
        ),
    )))

    assert not result.allowed
    assert "does not match" in result.reason
