"""Tenant-scoped daemon control-plane operations."""

from __future__ import annotations

from typing import Any, Dict

from ..safety.tool_definition_trust import tool_definition_identity
from .protocol import RPCError
from .tenants import (
    ROLE_ADMIN,
    ROLE_MEMBER,
    ROLE_VIEWER,
    TenantToolPolicy,
)


async def dispatch_control(
    server: Any,
    operation: str,
    params: Dict[str, Any],
    tenant_id: str,
    role: str,
) -> Any:
    if operation == "control.tenant.create":
        _require_instance_admin(tenant_id, role)
        sandbox = params.get("sandbox")
        sandbox = sandbox if isinstance(sandbox, dict) else {}
        record, token = server.tenants.create(
            str(params.get("name") or ""),
            role=str(params.get("role") or ROLE_MEMBER),
            policy=TenantToolPolicy.from_mapping(params.get("policy")),
            sandbox_backend=str(sandbox.get("backend") or ""),
            sandbox_network=(
                bool(sandbox["network"])
                if isinstance(sandbox.get("network"), bool) else None
            ),
            no_sandbox=bool(sandbox.get("no_sandbox", False)),
        )
        return {
            "tenant": record.as_dict(),
            "token": token,
            "token_shown_once": True,
        }
    if operation == "control.tenant.list":
        _require_instance_admin(tenant_id, role)
        return {"tenants": [item.as_dict() for item in server.tenants.list()]}
    if operation == "control.tenant.disable":
        _require_instance_admin(tenant_id, role)
        record = server.tenants.disable(str(params.get("tenant_id") or ""))
        return {"tenant": record.as_dict()}
    if operation == "control.tenant.rotate":
        _require_instance_admin(tenant_id, role)
        record, token = server.tenants.rotate(
            str(params.get("tenant_id") or ""))
        return {
            "tenant": record.as_dict(),
            "token": token,
            "token_shown_once": True,
        }
    if operation == "control.tenant.audit":
        _require_instance_admin(tenant_id, role)
        return {"audit": list(server.tenants.audit(
            limit=int(params.get("limit") or 100)))}
    if operation in {
        "control.tools.policy.get",
        "control.tools.policy.set",
    }:
        target = str(params.get("tenant_id") or tenant_id)
        if not target:
            raise ValueError("tenant_id 不能为空")
        minimum = (
            ROLE_VIEWER
            if operation == "control.tools.policy.get"
            else ROLE_MEMBER
        )
        _require_role(role, minimum, target, tenant_id)
        tenant_record = server.tenants.get(target)
        if tenant_record is None:
            raise KeyError(f"未知 tenant: {target}")
        if operation == "control.tools.policy.get":
            return {
                "tenant_id": target,
                "policy": tenant_record.policy.as_dict(),
            }
        updated = server.tenants.set_policy(
            target,
            TenantToolPolicy.from_mapping(params.get("policy")),
            actor=tenant_id or "instance-admin",
        )
        await server.agent_service.invalidate_runtime(target)
        return {"tenant_id": target, "policy": updated.policy.as_dict()}
    if operation in {
        "control.tools.snapshot",
        "control.tools.trust",
        "control.tools.revoke",
    }:
        target = str(params.get("tenant_id") or tenant_id)
        if not target:
            raise ValueError("tenant_id 不能为空")
        _require_role(role, ROLE_MEMBER, target, tenant_id)
        runtime, _agents = await server.agent_service._ensure_runtime(target)
        registry = runtime.tool_registry
        if registry is None:
            raise RPCError(
                "tenant runtime 未暴露 tool registry",
                code="catalog_unavailable",
            )
        trust_store = runtime.tool_definition_trust
        if operation == "control.tools.snapshot":
            records = []
            for name in registry.names():
                descriptor = registry.descriptor(name)
                prompt = registry.prompt_spec(name)
                if descriptor is None or prompt is None:
                    continue
                identity = tool_definition_identity(descriptor, prompt)
                status = _trust_status(trust_store, identity.key)
                records.append({
                    "name": name,
                    "source": descriptor.source.value,
                    "version": descriptor.version,
                    "fingerprint": identity.fingerprint,
                    "read_only": descriptor.read_only,
                    "tier": (
                        descriptor.tier.value
                        if descriptor.tier is not None else "core"
                    ),
                    "trust_status": status,
                    "trusted": status == "trusted",
                })
            digest = registry.catalog_digest()
            return {
                "tenant_id": target,
                "catalog_version": str(digest)[:12],
                "catalog_digest": str(digest),
                "tools": records,
                "policy": server.tenants.get(target).policy.as_dict(),
            }
        name = str(params.get("name") or "").strip()
        descriptor = registry.descriptor(name)
        prompt = registry.prompt_spec(name)
        if descriptor is None or prompt is None or trust_store is None:
            raise KeyError(f"未知工具: {name}")
        identity = tool_definition_identity(descriptor, prompt)
        if operation == "control.tools.trust":
            trust_store.approve(
                identity,
                approved_by=tenant_id or "instance-admin",
                metadata={"source": "daemon-control-plane"},
            )
            changed = True
        else:
            changed = trust_store.revoke(identity)
        return {
            "tenant_id": target,
            "name": name,
            "changed": bool(changed),
            "trust_status": _trust_status(trust_store, identity.key),
        }
    raise RPCError(
        f"未知 daemon control operation: {operation}",
        code="unknown_operation",
    )


def _trust_status(store: Any, key: str) -> str:
    if store is None:
        return "trusted"
    for record in store.records():
        if record.identity.key != key:
            continue
        return "revoked" if record.revoked else "trusted"
    return "new"


def _require_instance_admin(tenant_id: str, role: str) -> None:
    if tenant_id or role != ROLE_ADMIN:
        raise RPCError(
            "只有 daemon instance admin 可以管理 tenant",
            code="forbidden",
        )


def _require_role(
    role: str,
    minimum: str,
    target_tenant: str = "",
    caller_tenant: str = "",
) -> None:
    rank = {ROLE_VIEWER: 0, ROLE_MEMBER: 1, ROLE_ADMIN: 2}
    if target_tenant and role != ROLE_ADMIN and target_tenant != caller_tenant:
        raise RPCError("不能访问其他 tenant 的 control policy", code="forbidden")
    if rank.get(role, -1) < rank.get(minimum, 99):
        raise RPCError("control role 权限不足", code="forbidden")


__all__ = ["dispatch_control"]
