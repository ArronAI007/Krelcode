"""Build a tenant-scoped daemon agent runtime request."""

from __future__ import annotations

from typing import Any

from .server_runtime import DaemonAgentRuntimeRequest


def build_tenant_runtime_request(
    service: Any,
    tenant_id: str,
) -> DaemonAgentRuntimeRequest:
    key = str(tenant_id or "")
    config = dict(service.config)
    workspace_root = (
        service.tenant_workspace_provider(key)
        if service.tenant_workspace_provider is not None and key
        else service.workspace_root
    )
    sandbox_backend = service.sandbox_backend
    sandbox_network = service.sandbox_network
    no_sandbox = service.no_sandbox
    credential_prefix = ""
    if service.tenant_sandbox_provider is not None and key:
        override = service.tenant_sandbox_provider(key)
        if override is not None:
            sandbox_backend, sandbox_network, no_sandbox = override
    if service.tenant_credential_prefix_provider is not None and key:
        credential_prefix = service.tenant_credential_prefix_provider(key)
    trust_store_path = (
        service.tenant_trust_store_provider(key)
        if service.tenant_trust_store_provider is not None and key else ""
    )
    policy = (
        service.tenant_policy_provider(key)
        if service.tenant_policy_provider is not None and key else None
    )
    if policy is not None:
        tools = dict(config.get("tools") or {})
        tools.update(policy.as_dict())
        config["tools"] = tools
    return DaemonAgentRuntimeRequest(
        workspace_root=workspace_root,
        config_path=service.config_path,
        config=config,
        no_sandbox=no_sandbox,
        sandbox_backend=sandbox_backend,
        sandbox_network=sandbox_network,
        auto_approve=service.auto_approve,
        permission_mode=service.permission_mode,
        tenant_id=key,
        credential_prefix=credential_prefix,
        trust_store_path=trust_store_path,
        log=lambda text: service.log(f"[daemon:agent] {text}"),
    )


__all__ = ["build_tenant_runtime_request"]
