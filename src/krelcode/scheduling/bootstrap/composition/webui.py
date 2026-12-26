"""Compose the local Web UI and its tool-catalog control plane."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from krelcode.core.layout import WorkspaceLayout
from krelcode.execution.tools.catalog_control import ToolCatalogControlPlane
from krelcode.interfaces.webui.service import WebUIOptions, WebUIService
from .webui_live import build_live_status


def build_webui_service(
    loop: Any,
    context: Any,
    *,
    options: WebUIOptions,
    audit_path: Optional[Path] = None,
    audit_reader: object | None = None,
    observability: object | None = None,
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
        # CLI 实时状态：让 Web 端显示"终端里正在发生什么"，而不是只看磁盘事件
        live_status=build_live_status(loop, observability),
    )

__all__ = ["build_webui_service"]
