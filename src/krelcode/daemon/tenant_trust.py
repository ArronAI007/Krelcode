"""Tenant-scoped tool-definition trust store wiring."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..safety.tool_definition_trust import ToolDefinitionTrustStore


def apply_tenant_trust(loop: Any, request: Any) -> None:
    path = str(getattr(request, "trust_store_path", "") or "")
    if path:
        loop.dependencies.tool_definition_trust = ToolDefinitionTrustStore(
            Path(path))


__all__ = ["apply_tenant_trust"]
