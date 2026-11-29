"""Unified capability discovery stays read-only and source-attributed."""

from __future__ import annotations

from types import SimpleNamespace

from krelcode.capabilities import CapabilityRegistry
from krelcode.contracts.capability import CapabilityHealth, CapabilityKind
from krelcode.contracts.remote_task import RemoteAgentDescriptor
from krelcode.contracts.tool import ToolResult
from krelcode.tools.registry import ToolRegistry


class EchoTool:
    name = "echo"
    description = "echo input"
    parameters = {"type": "object", "properties": {}}

    async def execute(self, args, ctx):
        return ToolResult(content="ok")


def test_registry_aggregates_tools_mcp_skills_agents_and_remote_agents() -> None:
    registry = ToolRegistry([
        (EchoTool()),
    ])
    capability_registry = CapabilityRegistry(
        tools=registry,
        mcp_servers=lambda: ({
            "name": "github",
            "alive": True,
            "tools": 4,
            "oauth": True,
        },),
        skills=lambda: (
            SimpleNamespace(
                name="dependency-remediation",
                version="3.1",
                owner="security",
                source="project",
                description="Fix dependencies",
                deprecated=False,
                dependencies=("echo",),
            ),
        ),
        agent_definitions=lambda: (
            SimpleNamespace(
                name="reviewer",
                source="builtin",
                description="Review changes",
                allowed_tools=("echo",),
                model="mock",
                permission_mode="read-only",
                mcp_servers=(),
            ),
        ),
        remote_agents=lambda: (
            RemoteAgentDescriptor(
                agent_id="security-auditor",
                name="Security Auditor",
                version="2",
                tenant_scope="tenant-1",
                auth_schemes=("oauth",),
            ),
        ),
    )

    snapshot = capability_registry.snapshot()

    assert {item.kind for item in snapshot} == {
        CapabilityKind.TOOL,
        CapabilityKind.MCP_SERVER,
        CapabilityKind.SKILL,
        CapabilityKind.AGENT_DEFINITION,
        CapabilityKind.REMOTE_AGENT,
    }
    github = capability_registry.get(
        "github", kind=CapabilityKind.MCP_SERVER)
    assert github is not None
    assert github.health is CapabilityHealth.HEALTHY
    assert github.auth_mode == "oauth"
    assert github.metadata["tools"] == 4
    assert capability_registry.search("dependencies security")[0].name == (
        "dependency-remediation")


def test_registry_marks_unavailable_and_degraded_capabilities() -> None:
    capability_registry = CapabilityRegistry(
        mcp_servers=lambda: ({"name": "offline", "alive": False},),
        skills=lambda: (
            SimpleNamespace(
                name="old",
                source="global",
                description="old",
                deprecated=True,
            ),
        ),
    )

    items = {
        (CapabilityKind(item.kind), item.capability_id): item
        for item in capability_registry.snapshot()
    }

    assert items[(CapabilityKind.MCP_SERVER, "offline")].health is (
        CapabilityHealth.UNAVAILABLE)
    assert items[(CapabilityKind.SKILL, "old")].health is (
        CapabilityHealth.DEGRADED)
