"""Build a tenant-aware ExecutionSandbox from daemon/tenant config."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from ..safety.sandbox import ExecutionSandbox


def build_sandbox(server: Any, tenant_id: str = "") -> Optional[ExecutionSandbox]:
    tenant = server.tenants.get(tenant_id) if tenant_id else None
    if server.no_sandbox or (tenant is not None and tenant.no_sandbox):
        return None
    section = server.config.get("sandbox") or {}
    if not isinstance(section, dict):
        section = {}
    backend = (
        (tenant.sandbox_backend if tenant is not None else "")
        or server.sandbox_backend
        or section.get("backend", "auto")
    )
    network = (
        tenant.sandbox_network
        if tenant is not None and tenant.sandbox_network is not None
        else bool(server.sandbox_network)
        if server.sandbox_network is not None
        else bool(section.get("network", False))
    )
    raw_install_paths = (
        section.get("user_install_paths")
        or section.get("install_paths")
        or ()
    )
    if isinstance(raw_install_paths, str):
        raw_install_paths = [raw_install_paths]
    return ExecutionSandbox(
        server.workspace_root,
        backend=str(backend),
        network=network,
        allow_user_install=bool(section.get("user_install", True)),
        install_network=bool(section.get("install_network", True)),
        user_install_roots=tuple(
            Path(path).expanduser() for path in raw_install_paths),
    )


__all__ = ["build_sandbox"]
