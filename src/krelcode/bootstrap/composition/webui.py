"""Compose the local Web UI and its team tool-catalog control plane."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from ...core.layout import WorkspaceLayout
from ...tools.catalog_control import ToolCatalogControlPlane
from ...daemon.control_client import DaemonToolControlClient
from ...daemon.control_directory import TenantControlDirectory
from ...webui.service import WebUIOptions, WebUIService


def build_webui_service(
    loop: Any,
    context: Any,
    *,
    options: WebUIOptions,
    audit_path: Optional[Path] = None,
    audit_reader: object | None = None,
) -> Optional[WebUIService]:
    if not options.enabled:
        return None
    tooling = context.settings.tooling
    control = ToolCatalogControlPlane(
        loop.registry,
        trust_store=loop.dependencies.tool_definition_trust,
        profile=tooling.profile,
        packs=tooling.packs,
        allowlist=tooling.allowlist,
        denylist=tooling.denylist,
        loaded_tools=loop.tool_profile or (),
        policy_path=WorkspaceLayout.for_workspace(
            loop.tool_context.workspace_root).tool_catalog_policy,
    )
    return WebUIService(
        loop.tool_context.workspace_root,
        options,
        note=context.note,
        audit_path=audit_path,
        audit_reader=audit_reader,
        tool_control=control,
    )


def build_daemon_webui_service(
    workspace_root: Path,
    options: WebUIOptions,
    *,
    tenant_token: str,
    note: Optional[Callable[[str], None]] = None,
) -> Optional[WebUIService]:
    """Host the same Web control plane against one daemon tenant token."""
    if not options.enabled:
        return None
    control = DaemonToolControlClient(workspace_root, tenant_token)
    return WebUIService(
        workspace_root,
        options,
        note=note,
        tool_control=control,
    )


def build_daemon_multitenant_webui_service(
    workspace_root: Path,
    options: WebUIOptions,
    *,
    admin_token: Optional[str] = None,
    note: Optional[Callable[[str], None]] = None,
) -> Optional[WebUIService]:
    """Host one Web UI that can select among daemon tenants server-side."""
    if not options.enabled:
        return None
    directory = TenantControlDirectory(
        workspace_root, admin_token=admin_token)
    return WebUIService(
        workspace_root,
        options,
        note=note,
        tenant_control=directory,
    )


__all__ = [
    "build_daemon_multitenant_webui_service",
    "build_daemon_webui_service",
    "build_webui_service",
]
