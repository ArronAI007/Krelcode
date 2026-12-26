"""Build narrowed authority envelopes for delegated agents."""

from __future__ import annotations

from dataclasses import replace

from krelcode.contracts.isolation import TaskCapabilityGrant
from krelcode.contracts.memory_governance import narrow_memory_access_grant
from typing import Iterable, Optional, Sequence

from krelcode.contracts.agent_authority import AuthorityEnvelope
from krelcode.contracts.delegation import DelegationContract
from krelcode.contracts.tool import Tool


def paths_overlap(left: Sequence[str], right: Sequence[str]) -> bool:
    for first in left:
        first_norm = first.rstrip("/")
        for second in right:
            second_norm = second.rstrip("/")
            if (
                first_norm == second_norm
                or first_norm.startswith(second_norm + "/")
                or second_norm.startswith(first_norm + "/")
            ):
                return True
    return False


SHELL_TOOL_NAMES = frozenset({
    "run_command", "run_skill_script", "job_start", "job_output", "job_kill",
})
NETWORK_TOOL_NAMES = frozenset({"web_fetch", "web_search"})


def authority_systems(
    tools: Sequence[Tool],
    *,
    mcp_servers: Sequence[str] = (),
    network_allowed: bool = False,
) -> tuple[str, ...]:
    """Return the tool systems a tool set can actually reach.

    Used for both sides of a delegation: the parent envelope must describe the
    systems the parent itself can reach, otherwise every narrower child request
    (``shell``, ``mcp`` …) is reported as exceeding the parent authority and no
    subagent can be spawned at all.
    """
    names = {tool.name for tool in tools}
    systems = ["workspace"]
    if names & SHELL_TOOL_NAMES:
        systems.append("shell")
    if names & NETWORK_TOOL_NAMES or network_allowed:
        systems.append("network")
    if mcp_servers or any(name.startswith("mcp__") for name in names):
        systems.append("mcp")
    return tuple(systems)


def parent_authority_envelope(
    *,
    catalog: Sequence[Tool],
    tool_allowlist: Optional[Iterable[str]],
    mcp_allowlist: Optional[Iterable[str]],
    offered_mcp: Iterable[str],
    network_allowed: bool,
) -> AuthorityEnvelope:
    """Describe what the *parent* can reach, for delegation narrowing.

    The child envelope is verified against this one, so it must be derived from
    the parent's own catalog and allowlists rather than from the narrowed child
    request: otherwise every child request that is *legitimately* wider than
    this particular child (``shell``, ``mcp`` …) is reported as an escalation.
    """
    allowed = None if tool_allowlist is None else set(tool_allowlist)
    tools = [
        tool for tool in catalog if allowed is None or tool.name in allowed
    ]
    mcp_servers = (
        tuple(mcp_allowlist) if mcp_allowlist is not None else tuple(offered_mcp)
    )
    effective_network = bool(
        network_allowed
        or any(tool.name in NETWORK_TOOL_NAMES for tool in tools)
    )
    return AuthorityEnvelope(
        allowed_systems=authority_systems(
            tools, mcp_servers=mcp_servers,
            network_allowed=effective_network),
        allowed_tools=(
            tuple(tool_allowlist) if tool_allowlist is not None else None),
        allowed_mcp_servers=(
            tuple(mcp_allowlist) if mcp_allowlist is not None else None),
        network_allowed=effective_network,
    )


def child_capability_grant(
    *,
    parent_grant: Optional[TaskCapabilityGrant],
    definition: object | None,
    task_id: str,
    tenant_id: str,
) -> Optional[TaskCapabilityGrant]:
    """Narrow the parent's capability grant to the child's memory access."""
    memory_access = narrow_memory_access_grant(
        (
            getattr(parent_grant, "memory_access", None)
            if parent_grant is not None else None
        ),
        getattr(definition, "memory_access", None)
        if definition is not None else None,
    )
    if parent_grant is not None:
        return replace(parent_grant, memory_access=memory_access)
    if memory_access is None:
        return None
    return TaskCapabilityGrant(
        grant_id="",
        task_id=task_id,
        tenant_id=tenant_id,
        memory_access=memory_access,
    )


def build_subagent_authority(
    contract: DelegationContract,
    *,
    tools: Sequence[Tool],
    mcp_servers: Sequence[str],
    network_allowed: bool,
) -> AuthorityEnvelope:
    effective_network = bool(
        network_allowed
        or any(tool.name in NETWORK_TOOL_NAMES for tool in tools)
    )
    systems = (
        tuple(contract.scope.systems)
        if contract.scope.systems
        else authority_systems(
            tools, mcp_servers=mcp_servers,
            network_allowed=effective_network)
    )
    return AuthorityEnvelope(
        allowed_systems=tuple(systems),
        allowed_tools=tuple(tool.name for tool in tools),
        allowed_mcp_servers=tuple(mcp_servers),
        network_allowed=effective_network,
        write_scope=",".join(contract.scope.write_paths) or "workspace",
        allowed_read_paths=contract.scope.read_paths,
        allowed_write_paths=contract.scope.write_paths,
        denied_paths=contract.scope.deny_paths,
    )


__all__ = [
    "authority_systems",
    "child_capability_grant",
    "parent_authority_envelope",
    "build_subagent_authority",
    "paths_overlap",
]
