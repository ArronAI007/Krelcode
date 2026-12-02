"""MCP gateway: server/tool ACL, credentials delegation and tool-call audit."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import replace
from typing import Optional, Protocol, cast

from krelcode.contracts.gateway import (
    GatewayAuditPort,
    GatewayDependencyMode,
    GatewayDecision,
    GatewayLayer,
    MCPCallerAuthenticatorPort,
    MCPGatewayPort,
    MCPGatewayRequest,
    MCPGatewayResult,
    TenantQuotaPort,
)
from krelcode.contracts.application import RiskLevel
from krelcode.contracts.dependency_policy import (
    DependencyFailurePolicy,
    DependencyKind,
    default_dependency_failure_policy,
)
from krelcode.contracts.mcp_context import (
    CallerIdentity,
    MCPForwardingPlan,
    MCPProtocolContext,
    MCPProtocolGeneration,
)
from krelcode.contracts.mcp_task import MCPTaskHandle
from krelcode.mcp.client import SUPPORTED_PROTOCOL_VERSIONS
from .audit import NullGatewayAudit, StrictGatewayAudit
from .attempt_diagnostics import record_gateway_decision
from .dependency import blocking_dependency_reason
from .quota import normalize_quota_decision
from .principal import verified_principal_from_caller


class MCPGatewayError(RuntimeError):
    """Base error for MCP gateway execution."""


class _MCPClientPort(Protocol):
    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object],
        *,
        gateway_token: str = "",
    ) -> Mapping[str, object]: ...


class _MCPSupervisorPort(Protocol):
    @property
    def clients(self) -> Mapping[str, _MCPClientPort]: ...

    async def authorize(self, name: str) -> None: ...

    def status(self) -> Sequence[Mapping[str, object]]: ...

    def gateway_execution_token(self, name: str) -> str: ...


ToolPolicy = Callable[[MCPGatewayRequest], bool]


class MCPGateway(MCPGatewayPort):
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
        quota: Optional[TenantQuotaPort] = None,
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

    async def execute(self, request: MCPGatewayRequest) -> MCPGatewayResult:
        audit_id = f"mcp-{uuid.uuid4().hex}"
        dependency_reason = self._dependency_reason(request)
        if dependency_reason:
            decision = GatewayDecision(
                layer=GatewayLayer.MCP,
                allowed=False,
                reason=dependency_reason,
                route=f"mcp:{request.server}/{request.tool}",
                metadata={"audit_id": audit_id},
            )
            self._audit(
                request,
                "mcp.dependency_deny",
                decision,
                {"audit_id": audit_id},
            )
            return MCPGatewayResult(
                allowed=False,
                succeeded=False,
                reason=dependency_reason,
                audit_id=audit_id,
                decision=decision,
            )
        authenticated_request, caller, auth_reason = await self._authenticate(
            request)
        if caller is None:
            denied = GatewayDecision(
                layer=GatewayLayer.MCP,
                allowed=False,
                reason=auth_reason,
                route=f"mcp:{request.server}/{request.tool}",
                metadata={"audit_id": audit_id},
            )
            self._audit(
                authenticated_request,
                "mcp.auth_deny",
                denied,
                {"audit_id": audit_id, "auth_reason": auth_reason},
            )
            return MCPGatewayResult(
                allowed=False,
                succeeded=False,
                reason=auth_reason,
                audit_id=audit_id,
                decision=denied,
            )
        record_gateway_decision(
            self.metrics,
            GatewayLayer.MCP,
            "mcp.authentication.allow",
            GatewayDecision(
                layer=GatewayLayer.MCP,
                allowed=True,
                reason="caller authenticated",
            ),
        )
        protocol_context, protocol_reason = self._protocol_context(
            authenticated_request)
        if protocol_context is None:
            denied = GatewayDecision(
                layer=GatewayLayer.MCP,
                allowed=False,
                reason=protocol_reason,
                route=f"mcp:{request.server}/{request.tool}",
                metadata={"audit_id": audit_id},
            )
            self._audit(
                authenticated_request,
                "mcp.protocol_deny",
                denied,
                {"audit_id": audit_id, "protocol_reason": protocol_reason},
            )
            return MCPGatewayResult(
                allowed=False,
                succeeded=False,
                reason=protocol_reason,
                audit_id=audit_id,
                decision=denied,
            )
        record_gateway_decision(
            self.metrics,
            GatewayLayer.MCP,
            "mcp.protocol.allow",
            GatewayDecision(
                layer=GatewayLayer.MCP,
                allowed=True,
                reason=protocol_context.protocol_version,
            ),
        )
        authenticated_request = replace(
            authenticated_request,
            caller_identity=caller,
            protocol_context=protocol_context,
        )
        decision = self._authorize(authenticated_request, audit_id)
        if decision.allowed:
            record_gateway_decision(
                self.metrics,
                GatewayLayer.MCP,
                "mcp.policy.allow",
                decision,
                route_id=decision.route,
            )
        forwarding_plan = self._forwarding_plan(
            authenticated_request,
            caller,
            protocol_context,
        )
        if not decision.allowed:
            self._audit(
                authenticated_request,
                "mcp.deny",
                decision,
                {
                    "audit_id": audit_id,
                    "caller": caller.audit_record(),
                    "protocol": protocol_context.to_dict(),
                    "forwarding_plan": forwarding_plan.to_dict(),
                },
            )
            return MCPGatewayResult(
                allowed=False,
                succeeded=False,
                reason=decision.reason,
                audit_id=audit_id,
                decision=decision,
            )
        reserved = self._reserve(authenticated_request)
        if reserved.allowed:
            record_gateway_decision(
                self.metrics,
                GatewayLayer.MCP,
                "mcp.quota.allow",
                reserved,
                route_id=reserved.route,
            )
        if not reserved.allowed:
            self._audit(
                authenticated_request,
                "mcp.admit",
                reserved,
                {
                    "audit_id": audit_id,
                    "caller": caller.audit_record(),
                    "protocol": protocol_context.to_dict(),
                    "forwarding_plan": forwarding_plan.to_dict(),
                },
            )
            return MCPGatewayResult(
                allowed=False,
                succeeded=False,
                reason=reserved.reason,
                audit_id=audit_id,
                decision=reserved,
                metadata={
                    "caller_identity_digest": caller.identity_digest,
                    "protocol_context": protocol_context.to_dict(),
                    "forwarding_plan": forwarding_plan.to_dict(),
                },
            )
        client = self.supervisor.clients.get(authenticated_request.server)
        if client is None:
            reason = (
                "未知或未连接的 MCP server: "
                f"{authenticated_request.server}")
            failed = GatewayDecision(
                layer=GatewayLayer.MCP,
                allowed=False,
                reason=reason,
                route=f"mcp:{request.server}/{request.tool}",
            )
            self._audit(
                authenticated_request,
                "mcp.unavailable",
                failed,
                {
                    "audit_id": audit_id,
                    "caller": caller.audit_record(),
                    "protocol": protocol_context.to_dict(),
                    "forwarding_plan": forwarding_plan.to_dict(),
                },
            )
            if self.quota is not None:
                _settle_quota(
                    self.quota,
                    authenticated_request.context.tenant_id,
                    str(reserved.metadata.get("reservation_id") or ""),
                    tokens=0,
                    cost_usd=0.0,
                    usage_known=True,
                )
            return MCPGatewayResult(
                allowed=False,
                succeeded=False,
                reason=reason,
                audit_id=audit_id,
                decision=failed,
                metadata={
                    "caller_identity_digest": caller.identity_digest,
                    "protocol_context": protocol_context.to_dict(),
                    "forwarding_plan": forwarding_plan.to_dict(),
                },
            )
        started_at = time.monotonic()
        try:
            result = await self._call_tool(
                authenticated_request.server,
                client,
                forwarding_plan,
                dict(authenticated_request.arguments),
            )
        except Exception as exc:
            audit_error = ""
            try:
                self._audit(authenticated_request, "mcp.error", decision, {
                    "audit_id": audit_id,
                    "server": authenticated_request.server,
                    "tool": authenticated_request.tool,
                    "remote_tool": (
                        authenticated_request.remote_tool
                        or authenticated_request.tool),
                    "error_type": type(exc).__name__,
                    "reservation_id": str(
                        reserved.metadata.get("reservation_id") or ""),
                    "execution_status": _execution_status_for_error(exc),
                    "result_digest": "",
                    "side_effect_status": "unknown",
                    "idempotency_key": forwarding_plan.request_digest,
                    "caller": caller.audit_record(),
                    "protocol": protocol_context.to_dict(),
                    "forwarding_plan": forwarding_plan.to_dict(),
                })
            except Exception as audit_exc:
                audit_error = f"{type(audit_exc).__name__}: {audit_exc}"
            if self.quota is not None:
                _settle_quota(
                    self.quota,
                    authenticated_request.context.tenant_id,
                    str(reserved.metadata.get("reservation_id") or ""),
                    tokens=0,
                    cost_usd=0.0,
                )
            return MCPGatewayResult(
                allowed=True,
                succeeded=False,
                reason=f"{type(exc).__name__}: {exc}",
                audit_id=audit_id,
                decision=decision,
                metadata={
                    "server": authenticated_request.server,
                    "tool": authenticated_request.tool,
                    "caller_identity_digest": caller.identity_digest,
                    "protocol_context": protocol_context.to_dict(),
                    "forwarding_plan": forwarding_plan.to_dict(),
                    "execution_audit_error": audit_error,
                },
            )
        audit_error = ""
        try:
            self._audit(authenticated_request, "mcp.complete", decision, {
                "audit_id": audit_id,
                "server": authenticated_request.server,
                "tool": authenticated_request.tool,
                "remote_tool": (
                    authenticated_request.remote_tool
                    or authenticated_request.tool),
                "duration_ms": int(
                    (time.monotonic() - started_at) * 1000),
                "reservation_id": str(
                    reserved.metadata.get("reservation_id") or ""),
                "execution_status": "succeeded",
                "result_digest": _canonical_digest(result),
                "side_effect_status": "unknown",
                "idempotency_key": forwarding_plan.request_digest,
                "caller": caller.audit_record(),
                "protocol": protocol_context.to_dict(),
                "forwarding_plan": forwarding_plan.to_dict(),
            })
        except Exception as audit_exc:
            audit_error = f"{type(audit_exc).__name__}: {audit_exc}"
        if self.quota is not None:
            _settle_quota(
                self.quota,
                authenticated_request.context.tenant_id,
                str(reserved.metadata.get("reservation_id") or ""),
                tokens=0,
                cost_usd=0.0,
            )
        task_handle = (
            MCPTaskHandle.from_mapping(
                result,
                server=authenticated_request.server,
                tool=authenticated_request.tool,
                protocol_version=protocol_context.protocol_version,
                mcp_session_id=str(
                    authenticated_request.context.metadata.get(
                        "mcp_session_id") or ""),
                tool_invocation_id=authenticated_request.tool_call_id,
                runtime_task_id=authenticated_request.context.task_id,
            )
            if isinstance(result, Mapping) else None
        )
        return MCPGatewayResult(
            allowed=True,
            succeeded=True,
            result=result,
            audit_id=audit_id,
            decision=decision,
            task_handle=task_handle,
            metadata={
                "caller_identity_digest": caller.identity_digest,
                "protocol_context": protocol_context.to_dict(),
                "forwarding_plan": forwarding_plan.to_dict(),
                "execution_status": "succeeded",
                "result_digest": _canonical_digest(result),
                "execution_audit_error": audit_error,
            },
        )
    async def _authenticate(
        self,
        request: MCPGatewayRequest,
    ) -> tuple[MCPGatewayRequest, CallerIdentity | None, str]:
        if self.caller_authenticator is not None:
            try:
                identity = await self.caller_authenticator.authenticate(request)
            except Exception as exc:
                return (
                    request,
                    None,
                    "MCP caller authentication failed: "
                    f"{type(exc).__name__}",
                )
            if not isinstance(identity, CallerIdentity) or (
                not identity.authenticated
            ):
                return (
                    request,
                    None,
                    "MCP caller authentication was not established",
                )
        elif self.require_caller_auth:
            return (
                request,
                None,
                "MCP external entry requires caller authentication",
            )
        else:
            supplied_identity = request.caller_identity
            if supplied_identity is None:
                auth_method = str(
                    request.context.metadata.get("auth_method")
                    or "runtime_context"
                )
                identity = CallerIdentity(
                    principal_id=request.context.principal_id or "local",
                    tenant_id=request.context.tenant_id or "local",
                    auth_method=auth_method,
                    authenticated=True,
                )
            elif not supplied_identity.authenticated:
                return request, None, "MCP caller identity is not authenticated"
            else:
                identity = supplied_identity
            if self.enterprise_mode and (
                identity.principal_id in {"", "local"}
                or identity.tenant_id in {"", "local"}
                or identity.auth_method in {"", "local"}
            ):
                return (
                    request,
                    None,
                    "企业模式拒绝 MCP local identity 回退",
                )
        context = replace(
            request.context,
            tenant_id=identity.tenant_id,
            principal_id=identity.principal_id,
            verified_principal=verified_principal_from_caller(identity),
            metadata={
                **dict(request.context.metadata),
                "auth_method": identity.auth_method,
                "identity_digest": identity.identity_digest,
                "principal_source": "mcp-jwt"
                if identity.auth_method == "mcp-jwt"
                else "runtime_context",
            },
        )
        return (
            replace(
                request,
                context=context,
                caller_identity=identity,
            ),
            identity,
            "",
        )

    def _protocol_context(
        self,
        request: MCPGatewayRequest,
    ) -> tuple[MCPProtocolContext | None, str]:
        provided = request.protocol_context
        client = self.supervisor.clients.get(request.server)
        negotiated = (
            str(getattr(client, "server_protocol_version", "") or "")
            if client is not None else "")
        transport = (
            str(getattr(
                getattr(client, "_transport", None), "kind", "") or "")
            if client is not None else "")
        if provided is not None:
            if provided.generation is MCPProtocolGeneration.MODERN:
                return None, (
                    "Modern MCP requests are not enabled; "
                    "modern-to-legacy forwarding is unsupported")
            if (
                provided.protocol_version
                and provided.protocol_version not in SUPPORTED_PROTOCOL_VERSIONS
            ):
                return None, (
                    "MCP request protocol metadata contains an unverified "
                    "protocol version")
            if (
                provided.protocol_version
                and negotiated
                and provided.protocol_version != negotiated
            ):
                return None, (
                    "MCP request protocol metadata does not match the "
                    "negotiated endpoint version")
            return provided, ""
        generation = (
            MCPProtocolGeneration.LEGACY
            if negotiated else MCPProtocolGeneration.UNKNOWN)
        return MCPProtocolContext(
            generation=generation,
            protocol_version=negotiated,
            transport=transport,
            method="tools/call",
            limitations=(
                ("inferred from connected legacy client",)
                if negotiated else ("endpoint protocol not observed",)
            ),
        ), ""

    def _forwarding_plan(
        self,
        request: MCPGatewayRequest,
        caller: CallerIdentity,
        protocol_context: MCPProtocolContext,
    ) -> MCPForwardingPlan:
        remote_tool = request.remote_tool or request.tool
        arguments = dict(request.arguments)
        request_digest = _canonical_digest({
            "server": request.server,
            "tool": request.tool,
            "remote_tool": remote_tool,
            "arguments": arguments,
        })
        return MCPForwardingPlan(
            server=request.server,
            method="tools/call",
            tool_name=remote_tool,
            generation=protocol_context.generation,
            protocol_version=protocol_context.protocol_version,
            endpoint_id=request.server,
            mirrored_name=protocol_context.mirrored_name,
            name_mirror_required=False,
            caller_identity_digest=caller.identity_digest,
            protocol_context_digest=_canonical_digest(
                protocol_context.to_dict()),
            request_digest=request_digest,
            body_digest=_canonical_digest({
                "method": "tools/call",
                "params": {
                    "name": remote_tool,
                    "arguments": arguments,
                },
            }),
            policy_version=f"mcp-gateway/{self.dependency_mode.value}",
            validation_status="legacy_name_mirror_not_applicable",
        )

    async def _call_tool(
        self,
        server: str,
        client: _MCPClientPort,
        plan: MCPForwardingPlan,
        arguments: dict[str, object],
    ) -> Mapping[str, object]:
        actual_body_digest = _canonical_digest({
            "method": plan.method,
            "params": {
                "name": plan.tool_name,
                "arguments": arguments,
            },
        })
        if actual_body_digest != plan.body_digest:
            raise MCPGatewayError(
                "MCP forwarding request does not match its authorized plan")
        if (
            plan.name_mirror_required
            and plan.mirrored_name != plan.tool_name
        ):
            raise MCPGatewayError(
                "MCP forwarding name mirror does not match the body")
        token_provider = getattr(
            self.supervisor, "gateway_execution_token", None)
        token = (
            str(token_provider(server) or "")
            if callable(token_provider) else ""
        )
        if token:
            return await client.call_tool(
                plan.tool_name, arguments, gateway_token=token)
        return await client.call_tool(plan.tool_name, arguments)

    def _authorize(
        self,
        request: MCPGatewayRequest,
        audit_id: str,
    ) -> GatewayDecision:
        reason = self._policy_reason(request)
        if reason:
            return GatewayDecision(
                layer=GatewayLayer.MCP,
                allowed=False,
                reason=reason,
                route=f"mcp:{request.server}/{request.tool}",
                metadata={"audit_id": audit_id},
            )
        return GatewayDecision(
            layer=GatewayLayer.MCP,
            allowed=True,
            route=f"mcp:{request.server}/{request.tool}",
            metadata={
                "audit_id": audit_id,
                "server": request.server,
                "tool": request.tool,
                "remote_tool": request.remote_tool or request.tool,
            },
        )

    def _policy_reason(self, request: MCPGatewayRequest) -> str:
        allowed_servers = _string_values(
            request.context.metadata.get("mcp_servers"))
        if allowed_servers and request.server not in allowed_servers:
            return f"MCP server 不在租户允许列表: {request.server}"
        context_tools = _string_values(
            request.context.metadata.get("mcp_tool_allowlist"))
        if context_tools and not (
            request.tool in context_tools
            or f"{request.server}:{request.tool}" in context_tools
            or f"{request.server}__{request.tool}" in context_tools
        ):
            return f"MCP tool 不在上下文允许列表: {request.tool}"
        if self.tool_policy is not None and not self.tool_policy(request):
            return f"MCP tool 被 gateway policy 拒绝: {request.tool}"
        allowed = self.allowed_tools
        if allowed is None:
            return ""
        if isinstance(allowed, Mapping):
            if "*" in allowed:
                return "" if _tool_entry_allows(
                    allowed.get("*"), request.tool) else (
                        f"MCP tool 不在全局允许列表: {request.tool}")
            if request.server not in allowed:
                return f"MCP server 不在工具 ACL: {request.server}"
            return "" if _tool_entry_allows(
                allowed.get(request.server), request.tool) else (
                    f"MCP tool 不在工具 ACL: {request.server}/{request.tool}")
        names = _string_values(allowed)
        if request.tool not in names and (
            f"{request.server}:{request.tool}" not in names
        ):
            return f"MCP tool 不在工具 ACL: {request.tool}"
        return ""

    def _reserve(self, request: MCPGatewayRequest) -> GatewayDecision:
        if self.quota is None:
            return GatewayDecision(
                layer=GatewayLayer.MCP,
                allowed=True,
                route="quota:disabled",
            )
        reserve = getattr(self.quota, "reserve", None)
        if not callable(reserve):
            return GatewayDecision(
                layer=GatewayLayer.MCP,
                allowed=True,
                route="quota:unavailable",
            )
        try:
            decision = reserve(
                request.context.tenant_id,
                tokens=0,
                cost_usd=0.0,
                layer=GatewayLayer.MCP,
                task_id=request.context.task_id,
                attribution=request.context.usage_attribution(),
            )
        except TypeError:
            decision = reserve(
                request.context.tenant_id,
                tokens=0,
                cost_usd=0.0,
                task_id=request.context.task_id,
            )
        return normalize_quota_decision(decision, GatewayLayer.MCP)

    def _dependency_reason(self, request: MCPGatewayRequest) -> str:
        if self.require_caller_auth and self.caller_authenticator is None:
            return "strict gateway dependency unavailable: caller authenticator"
        risk = RiskLevel(str(
            request.context.metadata.get("risk", "medium")))
        audit_available = bool(getattr(self.audit, "available", True))
        quota_available = bool(
            self.quota is not None
            and callable(getattr(self.quota, "reserve", None))
            and callable(getattr(self.quota, "settle", None)))
        policy_available = (
            self.allowed_tools is not None or self.tool_policy is not None)
        return blocking_dependency_reason(
            self.dependency_policy,
            (
                (DependencyKind.AUDIT, audit_available, "audit"),
                (DependencyKind.QUOTA, quota_available, "quota"),
                (DependencyKind.POLICY, policy_available, "tool policy"),
            ),
            risk=risk,
            enterprise_mode=self.enterprise_mode,
            prefix=(
                "strict gateway dependency unavailable"
                if self.dependency_mode is GatewayDependencyMode.STRICT
                else "gateway dependency unavailable"
            ),
        )

    def _audit(
        self,
        request: MCPGatewayRequest,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
    ) -> None:
        record_gateway_decision(
            self.metrics,
            GatewayLayer.MCP,
            action,
            decision,
            route_id=decision.route,
        )
        self.audit.record(
            GatewayLayer.MCP,
            request.context,
            action,
            decision,
            metadata,
            correlation=request.context.correlation(
                tool_call_id=request.tool_call_id,
            ),
        )


def _string_values(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if (
        isinstance(value, (Sequence, Set))
        and not isinstance(value, (bytes, bytearray, str))
    ):
        return tuple(str(item) for item in value if str(item))
    return ()


def _canonical_digest(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _execution_status_for_error(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(token in text for token in (
        "timeout", "connection", "network", "transport",
    )):
        return "unknown"
    return "failed"


def _tool_entry_allows(value: object, tool: str) -> bool:
    if value is None or value == "*":
        return True
    if isinstance(value, str):
        return value == tool
    return tool in _string_values(value)


def _release_quota(
    quota: TenantQuotaPort,
    tenant_id: str,
) -> None:
    release = getattr(quota, "release", None)
    if not callable(release):
        return
    try:
        release(tenant_id, layer=GatewayLayer.MCP)
    except TypeError:
        release(tenant_id)


def _settle_quota(
    quota: TenantQuotaPort,
    tenant_id: str,
    reservation_id: str,
    *,
    tokens: int | None = None,
    cost_usd: float | None = None,
    usage_known: bool = True,
) -> None:
    settle = getattr(quota, "settle", None)
    if reservation_id and callable(settle):
        try:
            settle(
                reservation_id,
                tokens=tokens,
                cost_usd=cost_usd,
                usage_known=usage_known,
            )
            return
        except KeyError:
            pass
    _release_quota(quota, tenant_id)


__all__ = ["MCPGateway", "MCPGatewayError", "ToolPolicy"]
