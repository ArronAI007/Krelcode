"""Read-only aggregation of tools, MCP servers, skills and agent definitions."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence

from ..contracts.capability import (
    CapabilityDescriptor,
    CapabilityHealth,
    CapabilityKind,
    CapabilityRegistryPort,
    dedupe_capabilities,
)
from ..contracts.remote_task import RemoteAgentDescriptor
from ..contracts.tool import SideEffectKind, ToolSource, ToolTier
from ..tools.registry import ToolRegistry


class CapabilityRegistry(CapabilityRegistryPort):
    """Live catalogue without taking ownership of the underlying registries."""

    def __init__(
        self,
        *,
        tools: ToolRegistry | None = None,
        mcp_servers: Callable[
            [], Sequence[Mapping[str, object]]
        ] | None = None,
        skills: Callable[[], Sequence[object]] | None = None,
        agent_definitions: Callable[[], Sequence[object]] | None = None,
        remote_agents: Callable[
            [], Sequence[RemoteAgentDescriptor]
        ] | None = None,
    ) -> None:
        self.tools = tools
        self.mcp_servers = mcp_servers
        self.skills = skills
        self.agent_definitions = agent_definitions
        self.remote_agents = remote_agents

    def snapshot(self) -> tuple[CapabilityDescriptor, ...]:
        items: list[CapabilityDescriptor] = []
        mcp_rows = (
            tuple(self.mcp_servers()) if self.mcp_servers is not None else ())
        mcp_health = {
            str(item.get("name") or ""): _capability_health(item)
            for item in mcp_rows
            if str(item.get("name") or "")
        }
        if self.tools is not None:
            items.extend(_tool_capabilities(
                self.tools, mcp_health=mcp_health))
        if mcp_rows:
            items.extend(_mcp_capabilities(mcp_rows))
        if self.skills is not None:
            items.extend(_skill_capabilities(self.skills()))
        if self.agent_definitions is not None:
            items.extend(_agent_capabilities(self.agent_definitions()))
        if self.remote_agents is not None:
            items.extend(
                _remote_capabilities(self.remote_agents()))
        return dedupe_capabilities(items)

    def get(
        self,
        capability_id: str,
        *,
        kind: CapabilityKind | str | None = None,
    ) -> CapabilityDescriptor | None:
        normalized = str(capability_id or "").strip()
        expected = CapabilityKind(kind) if kind is not None else None
        for item in self.snapshot():
            if item.capability_id != normalized:
                continue
            if expected is None or CapabilityKind(item.kind) is expected:
                return item
        return None

    def search(
        self,
        query: str,
        *,
        kind: CapabilityKind | str | None = None,
        limit: int = 20,
    ) -> tuple[CapabilityDescriptor, ...]:
        terms = str(query or "").casefold().split()
        expected = CapabilityKind(kind) if kind is not None else None
        count = max(1, min(int(limit), 200))
        matches = []
        for item in self.snapshot():
            if expected is not None and CapabilityKind(item.kind) is not expected:
                continue
            haystack = " ".join((
                item.capability_id,
                item.name,
                item.description,
                item.owner,
                item.scope,
                item.provenance,
            )).casefold()
            if all(term in haystack for term in terms):
                matches.append(item)
        return tuple(matches[:count])

    def status_lines(
        self,
        *,
        kind: CapabilityKind | str | None = None,
    ) -> tuple[str, ...]:
        expected = CapabilityKind(kind) if kind is not None else None
        rows: list[str] = []
        for item in self.snapshot():
            item_kind = CapabilityKind(item.kind)
            if expected is not None and item_kind is not expected:
                continue
            detail = f"{item_kind.value} {item.capability_id}@{item.version}"
            if item.owner:
                detail += f" owner={item.owner}"
            detail += f" health={CapabilityHealth(item.health).value}"
            if item.gateway_layer:
                detail += f" gateway={item.gateway_layer}"
            rows.append(detail)
        return tuple(rows)


def _tool_capabilities(
    registry: ToolRegistry,
    *,
    mcp_health: Mapping[str, CapabilityHealth],
) -> list[CapabilityDescriptor]:
    rows: list[CapabilityDescriptor] = []
    for tool, descriptor in registry.entries():
        source = ToolSource(descriptor.source)
        health = (
            mcp_health.get(
                descriptor.mcp_server or "", CapabilityHealth.UNKNOWN)
            if source is ToolSource.MCP
            else CapabilityHealth.HEALTHY
        )
        rows.append(CapabilityDescriptor(
            capability_id=tool.name,
            kind=CapabilityKind.TOOL,
            name=tool.name,
            version=descriptor.version,
            owner=(
                descriptor.mcp_server
                or descriptor.plugin_name
                or source.value
            ),
            scope="project",
            description=str(getattr(tool, "description", "") or ""),
            gateway_layer=(
                "mcp" if source is ToolSource.MCP else "tool"),
            health=health,
            auth_mode=(
                "delegated" if source is ToolSource.MCP else "local"),
            provenance=source.value,
            metadata={
                "read_only": descriptor.read_only,
                "tier": (
                    ToolTier(descriptor.tier).value
                    if descriptor.tier is not None else ""
                ),
                "execution_runtime": (
                    descriptor.resolved_execution_runtime.value),
                "mcp_server": descriptor.mcp_server or "",
                "side_effect": SideEffectKind(
                    descriptor.side_effect.kind).value,
                "required_feature": descriptor.required_feature or "",
            },
        ))
    return rows


def _mcp_capabilities(
    servers: Sequence[Mapping[str, object]],
) -> list[CapabilityDescriptor]:
    rows: list[CapabilityDescriptor] = []
    for raw in servers:
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        health = _capability_health(raw)
        source = str(raw.get("source") or "mcp")
        rows.append(CapabilityDescriptor(
            capability_id=name,
            kind=CapabilityKind.MCP_SERVER,
            name=name,
            version=str(raw.get("declared_version") or "1"),
            owner=str(raw.get("owner") or "mcp"),
            scope="project",
            description=str(raw.get("server") or name),
            gateway_layer="mcp",
            health=health,
            auth_mode="oauth" if raw.get("oauth") else "server",
            provenance=source,
            metadata={
                "transport": str(raw.get("transport") or ""),
                "tools": _int(raw.get("tools")),
                "prompts": _int(raw.get("prompts")),
                "resources": _int(raw.get("resources")),
                "resource_templates": _int(raw.get("resource_templates")),
                "health": raw.get("health") or {},
                "lifecycle": str(raw.get("lifecycle") or ""),
                "source_path": str(raw.get("source_path") or ""),
                "plugin": str(raw.get("plugin") or ""),
                "plugin_version": str(raw.get("plugin_version") or ""),
                "config_revision": str(
                    raw.get("config_revision") or ""),
            },
        ))
    return rows


def _capability_health(raw: Mapping[str, object]) -> CapabilityHealth:
    value = str(raw.get("health_status") or "").strip()
    if value:
        try:
            return CapabilityHealth(value)
        except ValueError:
            return CapabilityHealth.UNKNOWN
    return (
        CapabilityHealth.HEALTHY
        if bool(raw.get("alive", False))
        else CapabilityHealth.UNAVAILABLE
    )


def _skill_capabilities(
    skills: Sequence[object],
) -> list[CapabilityDescriptor]:
    rows: list[CapabilityDescriptor] = []
    for skill in skills:
        name = str(getattr(skill, "name", "") or "").strip()
        if not name:
            continue
        version = str(getattr(skill, "version", "") or "1").strip()
        source = str(getattr(skill, "source", "") or "skill")
        rows.append(CapabilityDescriptor(
            capability_id=name,
            kind=CapabilityKind.SKILL,
            name=name,
            version=version,
            owner=str(getattr(skill, "owner", "") or ""),
            scope=_scope_from_source(source),
            description=str(getattr(skill, "description", "") or ""),
            gateway_layer="skill",
            health=(
                CapabilityHealth.DEGRADED
                if bool(getattr(skill, "deprecated", False))
                else CapabilityHealth.HEALTHY
            ),
            dependencies=_strings(getattr(skill, "dependencies", ())),
            provenance=source,
            metadata={
                "applicability": str(
                    getattr(skill, "applicability", "") or ""),
                "required_tools": list(
                    _strings(getattr(skill, "required_tools", ()))),
                "required_permissions": list(
                    _strings(getattr(skill, "required_permissions", ()))),
            },
        ))
    return rows


def _agent_capabilities(
    agents: Sequence[object],
) -> list[CapabilityDescriptor]:
    rows: list[CapabilityDescriptor] = []
    for agent in agents:
        name = str(getattr(agent, "name", "") or "").strip()
        if not name:
            continue
        source = str(getattr(agent, "source", "") or "agent")
        rows.append(CapabilityDescriptor(
            capability_id=name,
            kind=CapabilityKind.AGENT_DEFINITION,
            name=name,
            version="1",
            owner=source,
            scope=_scope_from_source(source),
            description=str(getattr(agent, "description", "") or ""),
            gateway_layer="agent",
            health=CapabilityHealth.HEALTHY,
            dependencies=_strings(getattr(agent, "allowed_tools", ())),
            provenance=source,
            metadata={
                "model": str(getattr(agent, "model", "") or ""),
                "permission_mode": str(
                    getattr(agent, "permission_mode", "") or ""),
                "mcp_servers": list(
                    _strings(getattr(agent, "mcp_servers", ()))),
            },
        ))
    return rows


def _remote_capabilities(
    agents: Sequence[RemoteAgentDescriptor],
) -> list[CapabilityDescriptor]:
    return [
        CapabilityDescriptor(
            capability_id=agent.agent_id,
            kind=CapabilityKind.REMOTE_AGENT,
            name=agent.name,
            version=agent.version,
            owner=agent.tenant_scope or "remote",
            scope=agent.tenant_scope or "tenant",
            description=agent.description,
            gateway_layer="agent",
            health=(
                CapabilityHealth.HEALTHY
                if agent.healthy else CapabilityHealth.UNAVAILABLE
            ),
            auth_mode=",".join(agent.auth_schemes),
            provenance=agent.protocol,
            metadata={
                "protocol": agent.protocol,
                "endpoint": agent.endpoint,
                "capabilities": list(agent.capabilities),
                "input_modes": list(agent.input_modes),
                "output_modes": list(agent.output_modes),
            },
        )
        for agent in agents
    ]


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, Sequence):
        return tuple(
            str(item) for item in value if str(item).strip())
    return ()


def _scope_from_source(source: str) -> str:
    normalized = str(source or "").lower()
    if normalized.startswith("global"):
        return "global"
    if normalized.startswith("project"):
        return "project"
    if normalized.startswith("builtin"):
        return "global"
    return "custom"


def _int(value: object) -> int:
    try:
        return int(value) if isinstance(value, (int, float, str)) else 0
    except (TypeError, ValueError):
        return 0


__all__ = ["CapabilityRegistry"]
