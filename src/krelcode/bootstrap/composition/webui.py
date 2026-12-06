"""Compose the local Web UI and its team tool-catalog control plane."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from ...core.layout import WorkspaceLayout
from ...tools.catalog_control import ToolCatalogControlPlane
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

__all__ = ["build_webui_service"]
