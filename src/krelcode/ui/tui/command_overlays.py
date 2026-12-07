"""Build command-result overlays and schedule remote model discovery."""

from __future__ import annotations

import asyncio
from typing import Callable, Optional

from .interactive import (
    ChoiceOverlay,
    HelpOverlay,
    TreeRow,
    tree_rows_from_lines,
)
from .overlay import Overlay
from .overlay_actions import tree_overlay


def schedule_model_discovery(
    catalog: object,
    overlay: ChoiceOverlay,
    current: str,
    render: Callable[[], None],
) -> None:
    if not callable(catalog):
        return

    async def discover() -> None:
        try:
            models = await asyncio.to_thread(catalog, discover=True)
        except (OSError, TypeError, ValueError):
            return
        if not overlay.active or not models:
            return
        overlay.options = tuple(models)
        overlay.selected = (
            overlay.options.index(current) if current in overlay.options else 0)
        render()

    try:
        asyncio.get_running_loop().create_task(discover())
    except RuntimeError:
        return


def build_command_overlay(
    command: str,
    result: object,
    *,
    model_switch: object | None,
    current_model: str,
    controller: object | None,
    emit: Callable[[str], None],
    refresh: Callable[[], None],
    render_overlay: Callable[[], None],
) -> Optional[Overlay]:
    output = tuple(getattr(result, "output", ()))
    if not output:
        return None
    name = command.strip().split(maxsplit=1)[0]
    if name == "/help":
        return HelpOverlay(lines=output)
    if name == "/tree":
        raw = getattr(result, "data", {}).get("tree_rows")
        rows: tuple[TreeRow, ...] = ()
        if isinstance(raw, (tuple, list)):
            rows = tuple(
                TreeRow(
                    str(item.get("id", "")),
                    str(item.get("label", "")),
                    int(item.get("depth", 0)),
                    str(item.get("parent", "")),
                )
                for item in raw if isinstance(item, dict)
            )
        return tree_overlay(
            rows or tree_rows_from_lines(output),
            controller, emit, refresh=refresh)
    if name == "/model":
        catalog = getattr(model_switch, "models", None)
        models = tuple(catalog()) if callable(catalog) else ()
        if not models:
            return HelpOverlay(id="model", lines=output)
        index = models.index(current_model) if current_model in models else 0
        overlay = ChoiceOverlay(
            "model", "Models · Enter 切换 · Esc 取消", models, index,
            searchable=True)
        schedule_model_discovery(catalog, overlay, current_model, render_overlay)
        return overlay
    return None


__all__ = ["build_command_overlay", "schedule_model_discovery"]
