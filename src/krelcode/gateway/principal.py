"""Gateway-level principal verification and compatibility projection."""

from __future__ import annotations

from dataclasses import replace
from typing import Optional

from krelcode.contracts.gateway_request import GatewayContext
from krelcode.contracts.mcp_context import CallerIdentity
from krelcode.contracts.principal import (
    PrincipalVerificationSource,
    VerifiedPrincipal,
)
from krelcode.contracts.identity import RuntimeIdentity


class PrincipalVerificationError(RuntimeError):
    """The gateway cannot establish a policy subject for the request."""


def resolve_gateway_principal(
    context: GatewayContext,
    *,
    fallback_identity: Optional[RuntimeIdentity] = None,
    enterprise_mode: bool = False,
) -> tuple[GatewayContext, VerifiedPrincipal]:
    """Resolve a trusted principal without allowing enterprise local fallback."""

    supplied = context.verified_principal
    if supplied is not None:
        _validate_projection(context, supplied)
        if supplied.authenticated or not enterprise_mode:
            return context, supplied
        raise PrincipalVerificationError(
            "企业模式要求 authenticated verified principal")
    fallback = fallback_identity or RuntimeIdentity()
    principal_id = (
        fallback.principal_id
        if context.principal_id in {"", "local"}
        and fallback.principal_id not in {"", "local"}
        else context.principal_id
    )
    tenant_id = (
        fallback.tenant_id
        if context.tenant_id in {"", "local"}
        and fallback.tenant_id not in {"", "local"}
        else context.tenant_id
    )
    auth_method = (
        str(context.metadata.get("auth_method") or "").strip()
        or fallback.auth_method
    )
    local = (
        principal_id in {"", "local"}
        or tenant_id in {"", "local"}
        or auth_method in {"", "local"}
    )
    if enterprise_mode and local:
        raise PrincipalVerificationError(
            "企业模式拒绝 principal/tenant/auth_method 的 local 回退")
    principal = VerifiedPrincipal(
        principal_id=principal_id or "local",
        tenant_id=tenant_id or "local",
        organization_id=(
            str(context.metadata.get("organization_id") or "").strip()
            or fallback.organization_id
        ),
        auth_method=auth_method or "local",
        source=(
            PrincipalVerificationSource.LOCAL
            if local else PrincipalVerificationSource.RUNTIME_CONTEXT
        ),
        trust_domain=str(
            context.metadata.get("trust_domain")
            or ("local" if local else "runtime")
        ),
        authenticated=not local,
        scopes=fallback.scopes,
        metadata={"projected_from": "runtime_identity"},
    )
    return replace(
        context,
        principal_id=principal.principal_id,
        tenant_id=principal.tenant_id,
        verified_principal=principal,
    ), principal


def verified_principal_from_caller(
    caller: CallerIdentity,
) -> VerifiedPrincipal:
    source = (
        PrincipalVerificationSource.JWT
        if caller.auth_method == "mcp-jwt"
        else PrincipalVerificationSource.API_KEY
        if caller.auth_method == "api-key"
        else PrincipalVerificationSource.MTLS
        if caller.auth_method == "mtls"
        else PrincipalVerificationSource.RUNTIME_CONTEXT
    )
    return VerifiedPrincipal(
        principal_id=caller.principal_id,
        tenant_id=caller.tenant_id,
        organization_id=caller.organization_id,
        auth_method=caller.auth_method,
        source=source,
        trust_domain=str(caller.metadata.get("issuer") or "mcp"),
        authenticated=caller.authenticated,
        scopes=_scopes(caller.metadata.get("scopes")),
        claims_digest=caller.claims_digest,
        metadata=caller.metadata,
    )


def _validate_projection(
    context: GatewayContext,
    principal: VerifiedPrincipal,
) -> None:
    if (
        context.principal_id not in {"", "local"}
        and context.principal_id != principal.principal_id
    ):
        raise PrincipalVerificationError(
            "GatewayContext principal 与 VerifiedPrincipal 不一致")
    if (
        context.tenant_id not in {"", "local"}
        and context.tenant_id != principal.tenant_id
    ):
        raise PrincipalVerificationError(
            "GatewayContext tenant 与 VerifiedPrincipal 不一致")


def _scopes(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in value)
    return ()


__all__ = [
    "PrincipalVerificationError",
    "resolve_gateway_principal",
    "verified_principal_from_caller",
]
