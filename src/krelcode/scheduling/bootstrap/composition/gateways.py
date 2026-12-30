"""Install gateway-backed execution runtimes in the production graph."""

from __future__ import annotations

from typing import Callable, Mapping, Optional, Sequence

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.query_executor import LoopTurnExecutor
from krelcode.decision.agent.turn.entry.runtime_adapter import as_turn_control
from krelcode.contracts.gateway_decision import GatewayDependencyMode
from krelcode.contracts.gateway_request import MCPGatewayRequest
from krelcode.contracts.gateway_ports import GatewayAuditPort, MCPCallerAuthenticatorPort, GatewayQuotaPort
from krelcode.contracts.mcp_bridge import MCPBridgePolicy
from krelcode.core.messages import ToolCall
from krelcode.decision.local_policy import LocalPolicy, PolicyViolation
from krelcode.contracts.runtime_task import RuntimeRetryPolicy
from krelcode.contracts.identity import HarnessReleaseIdentity, RuntimeIdentity, RuntimeSandboxBinding
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskRuntimePort
from krelcode.contracts.dependency_policy import DependencyFailurePolicy
from krelcode.contracts.tool import ToolExecutionRuntime
from krelcode.scheduling.gateway.agent import AgentGateway, AgentRoute
from krelcode.scheduling.gateway.mcp import MCPGateway
from krelcode.scheduling.gateway.mcp_auth import MCPCallerAuthConfig, MCPCallerTokenAuthenticator
from krelcode.scheduling.gateway.mcp_policy import MCPParameterPolicy
from krelcode.scheduling.gateway.quota import InMemoryGatewayQuota
from krelcode.execution.mcp.supervisor import MCPSupervisor
from krelcode.execution.tools.runtime.execution import LocalToolRuntime, MCPRuntime, RemoteRuntime, SandboxRuntime, resolver_from_registry
from krelcode.execution.tools.runtime.router import ExecutionRuntimeRouter


GATEWAY_MODES = ("auto", "local", "service", "distributed")


def resolve_gateway_mode(mode: str, *, daemon: bool = False) -> str:
    """Resolve ``gateway.mode``; ``auto`` is local for CLI and service in daemon."""
    normalized = (mode or "auto").strip().lower()
    if normalized == "auto":
        return "service" if daemon else "local"
    if normalized not in GATEWAY_MODES:
        raise ValueError(
            f"未知 gateway.mode={mode!r}；可用: {', '.join(GATEWAY_MODES)}")
    return normalized


def mcp_gateway_required(
    *,
    policy_enforced: bool,
    server_statuses: Sequence[object] = (),
    mcp_config: Optional[Mapping[str, object]] = None,
) -> bool:
    """Only build the MCP gateway boundary when MCP is configured/enforced."""
    return bool(policy_enforced or server_statuses or mcp_config)


def install_mcp_gateway(
    loop: AgentLoop,
    supervisor: MCPSupervisor,
    *,
    quota: Optional[GatewayQuotaPort] = None,
    audit: Optional[GatewayAuditPort] = None,
    allowed_tools: Optional[Mapping[str, object] | Sequence[str]] = None,
    tool_policy: Optional[Callable[[MCPGatewayRequest], bool]] = None,
    caller_authenticator: Optional[MCPCallerAuthenticatorPort] = None,
    require_caller_auth: bool = False,
    dependency_policy: Optional[DependencyFailurePolicy] = None,
    dependency_mode: GatewayDependencyMode | str = (
        GatewayDependencyMode.BEST_EFFORT),
    strict_policy: bool = False,
) -> MCPGateway:
    """Route every MCP tool call through the MCP gateway.

    The concrete adapter still owns transport, OAuth and schema discovery.
    Gateway admission and audit are therefore a production-path boundary, not
    an optional parallel API.
    """
    resolved_mode = GatewayDependencyMode(dependency_mode)
    if resolved_mode is GatewayDependencyMode.STRICT:
        supervisor.require_gateway_execution()
    gateway = MCPGateway(
        supervisor,
        metrics=getattr(loop.llm, "metrics", None),
        quota=quota,
        audit=audit,
        allowed_tools=allowed_tools,
        tool_policy=tool_policy,
        caller_authenticator=caller_authenticator,
        require_caller_auth=require_caller_auth,
        dependency_policy=dependency_policy,
        dependency_mode=resolved_mode,
        strict_policy=strict_policy,
    )
    resolver = resolver_from_registry(loop.registry)
    router = ExecutionRuntimeRouter(
        resolver,
        runtimes={
            ToolExecutionRuntime.LOCAL: LocalToolRuntime(resolver),
            ToolExecutionRuntime.MCP: MCPRuntime(
                resolver,
                gateway=gateway,
            ),
            ToolExecutionRuntime.SANDBOX: SandboxRuntime(resolver),
            ToolExecutionRuntime.REMOTE: RemoteRuntime(resolver),
        },
    )
    loop.services.core.execution_runtime = router
    loop.dependencies.execution_runtime = router
    return gateway


def install_strict_mcp_gateway(
    loop: AgentLoop,
    supervisor: MCPSupervisor,
    policy: LocalPolicy,
    *,
    quota: Optional[GatewayQuotaPort] = None,
    audit: Optional[GatewayAuditPort] = None,
    caller_authenticator: Optional[MCPCallerAuthenticatorPort] = None,
) -> MCPGateway:
    """Install the mandatory MCP boundary for managed strict policy mode."""

    bridge_raw = policy.mcp_gateway.get("bridge")
    if bridge_raw is not None and not isinstance(bridge_raw, Mapping):
        raise PolicyViolation("personal.mcp_gateway.bridge 必须是 table")
    bridge_policy = MCPBridgePolicy.from_mapping(bridge_raw)
    if bridge_policy.enabled:
        raise PolicyViolation(
            "MCP bridge 已配置，但当前未安装 bridge adapter；"
            "请保持 bridge.enabled=false")
    parameter_policy = MCPParameterPolicy.from_mapping(
        policy.mcp_gateway,
        workspace_root=loop.tool_context.workspace_root,
        fallback_allowed_tools=policy.allowed_tools,
        fallback_denied_paths=policy.denied_paths,
    )

    def managed_tool_policy(request: MCPGatewayRequest) -> bool:
        name = str(getattr(request, "tool", "") or "")
        arguments = getattr(request, "arguments", {}) or {}
        reason = policy.deny_tool_reason(
            ToolCall(
                id=str(getattr(request, "tool_call_id", "") or "mcp"),
                name=name,
                arguments=dict(arguments),
            ),
            loop.tool_context.workspace_root,
        )
        if reason is not None:
            return False
        return not parameter_policy.rejection_reason(request)

    auth_raw = policy.mcp_gateway.get("caller_auth")
    auth_config = (
        MCPCallerAuthConfig(
            issuer=str(auth_raw.get("issuer") or ""),
            jwks_uri=str(auth_raw.get("jwks_uri") or ""),
            audience=str(auth_raw.get("audience") or ""),
            required_scopes={
                str(key): tuple(str(item) for item in (
                    (values,) if isinstance(values, str) else values))
                for key, values in dict(
                    auth_raw.get("required_scopes") or {}).items()
                if isinstance(values, (str, list, tuple, set))
            },
            allow_delegation=bool(
                auth_raw.get("allow_delegation", False)),
            require_delegation=bool(
                auth_raw.get("require_delegation", False)),
        )
        if isinstance(auth_raw, Mapping) and auth_raw else None
    )
    resolved_authenticator = caller_authenticator or (
        MCPCallerTokenAuthenticator(auth_config)
        if auth_config is not None else None
    )

    return install_mcp_gateway(
        loop,
        supervisor,
        quota=quota or InMemoryGatewayQuota(),
        audit=audit,
        caller_authenticator=resolved_authenticator,
        require_caller_auth=resolved_authenticator is not None,
        dependency_mode=GatewayDependencyMode.STRICT,
        tool_policy=managed_tool_policy,
        strict_policy=True,
    )


def install_agent_gateway(
    loop: AgentLoop,
    task_runtime: RuntimeTaskRuntimePort,
    *,
    identity: Optional[RuntimeIdentity] = None,
    harness_release: Optional[HarnessReleaseIdentity] = None,
    retry_policy: Optional[RuntimeRetryPolicy] = None,
    sandbox_binding: Optional[RuntimeSandboxBinding] = None,
    routes: Optional[
        Mapping[str, RuntimeTaskExecutorPort | AgentRoute]
    ] = None,
    allowed_agents: Optional[Sequence[str]] = None,
    quota: Optional[GatewayQuotaPort] = None,
    audit: Optional[GatewayAuditPort] = None,
    release_control: Optional[object] = None,
    dependency_policy: Optional[DependencyFailurePolicy] = None,
    dependency_mode: GatewayDependencyMode | str = (
        GatewayDependencyMode.BEST_EFFORT),
    strict_policy: bool = False,
    mode: str = "service",
) -> AgentGateway:
    """Expose the production task-admission gateway in the runtime graph."""
    return AgentGateway(
        task_runtime,
        metrics=getattr(loop.llm, "metrics", None),
        default_executor=LoopTurnExecutor(
            as_turn_control(loop),
            expected_release=harness_release,
        ),
        routes=routes,
        allowed_agents=allowed_agents,
        quota=quota,
        audit=audit,
        release_control=release_control,
        dependency_policy=dependency_policy,
        identity=identity,
        harness_release=harness_release,
        retry_policy=retry_policy,
        sandbox_binding=sandbox_binding,
        dependency_mode=dependency_mode,
        strict_policy=strict_policy,
        mode=mode,
    )


def configured_agent_gateway_quota(
    *,
    policy_enforced: bool,
    quota: Optional[GatewayQuotaPort] = None,
) -> Optional[GatewayQuotaPort]:
    """Keep Agent gateway quota wiring optional for local runs."""
    if quota is not None:
        return quota
    return InMemoryGatewayQuota() if policy_enforced else None


__all__ = [
    "configured_agent_gateway_quota",
    "install_agent_gateway",
    "mcp_gateway_required",
    "install_mcp_gateway",
    "resolve_gateway_mode",
]
