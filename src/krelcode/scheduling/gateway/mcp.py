"""MCP gateway: server/tool ACL, credentials delegation and tool-call audit."""


import hashlib
import json
from collections.abc import Callable, Mapping, Sequence, Set
from typing import Optional, Protocol, cast

from krelcode.contracts.gateway_decision import GatewayDependencyMode
from krelcode.contracts.gateway_decision import GatewayLayer
from krelcode.contracts.gateway_request import MCPGatewayRequest
from krelcode.contracts.gateway_ports import GatewayAuditPort, MCPCallerAuthenticatorPort, MCPGatewayPort, GatewayQuotaPort
from krelcode.contracts.dependency_policy import DependencyFailurePolicy, default_dependency_failure_policy
from .audit import NullGatewayAudit, StrictGatewayAudit


from .mcp_execution import MCPGatewayExecutionMixin








ToolPolicy = Callable[[MCPGatewayRequest], bool]


from .mcp_support import (
    MCPGatewayError as MCPGatewayError,
    _MCPClientPort as _MCPClientPort,
    _MCPSupervisorPort as _MCPSupervisorPort,
    _canonical_digest as _canonical_digest,
    _execution_status_for_error as _execution_status_for_error,
    _release_quota as _release_quota,
    _settle_quota as _settle_quota,
    _string_values as _string_values,
    _tool_entry_allows as _tool_entry_allows,
)


class MCPGateway(
    MCPGatewayExecutionMixin,
MCPGatewayPort):
    """Central policy facade over the existing MCP protocol implementation.

    The gateway never owns MCP transport, OAuth token storage or tool schema
    discovery.  An optional caller authenticator establishes the external
    subject before protocol validation and tool authorization.  The resulting
    protocol context and forwarding plan stay separate from caller identity.
    """

    def __init__(
        self,
        supervisor: _MCPSupervisorPort | object,
        *,
        allowed_tools: Optional[
            Mapping[str, object] | Sequence[str]
        ] = None,
        tool_policy: Optional[ToolPolicy] = None,
        quota: Optional[GatewayQuotaPort] = None,
        audit: Optional[GatewayAuditPort] = None,
        caller_authenticator: Optional[MCPCallerAuthenticatorPort] = None,
        require_caller_auth: bool = False,
        dependency_policy: Optional[DependencyFailurePolicy] = None,
        dependency_mode: GatewayDependencyMode | str = (
            GatewayDependencyMode.BEST_EFFORT),
        enterprise_mode: bool = False,
        metrics: Optional[object] = None,
    ) -> None:
        self.supervisor = cast(_MCPSupervisorPort, supervisor)
        self.allowed_tools = allowed_tools
        self.tool_policy = tool_policy
        self.quota = quota
        self.dependency_mode = GatewayDependencyMode(dependency_mode)
        self.dependency_policy = (
            dependency_policy
            or default_dependency_failure_policy(
                strict=(
                    self.dependency_mode is GatewayDependencyMode.STRICT))
        )
        resolved_audit = audit or NullGatewayAudit()
        self.audit = (
            StrictGatewayAudit(resolved_audit)
            if self.dependency_mode is GatewayDependencyMode.STRICT
            else resolved_audit
        )
        self.caller_authenticator = caller_authenticator
        self.require_caller_auth = bool(require_caller_auth)
        self.enterprise_mode = bool(enterprise_mode)
        self.metrics = metrics

    @property
    def server_registry(self) -> tuple[Mapping[str, object], ...]:
        return tuple(self.supervisor.status())

    async def authorize(self, server: str) -> None:
        await self.supervisor.authorize(server)

    def set_allowed_tools(
        self,
        allowed_tools: Optional[Mapping[str, object] | Sequence[str]],
    ) -> None:
        self.allowed_tools = allowed_tools





















# re-exported from .mcp_support (public surface preserved)
from .mcp_support import (
    MCPGatewayError as MCPGatewayError,
    _MCPClientPort as _MCPClientPort,
    _MCPSupervisorPort as _MCPSupervisorPort,
    _canonical_digest as _canonical_digest,
    _execution_status_for_error as _execution_status_for_error,
    _release_quota as _release_quota,
    _settle_quota as _settle_quota,
    _string_values as _string_values,
    _tool_entry_allows as _tool_entry_allows,
)



__all__ = ["MCPGateway", "MCPGatewayError", "ToolPolicy"]
