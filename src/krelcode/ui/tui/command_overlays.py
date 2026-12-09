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
    *,
    task_slot: object | None = None,
    configured_only: bool = False,
) -> None:
    if not callable(catalog):
        return

    existing = (
        getattr(task_slot, "model_discovery_task", None)
        if task_slot is not None else None)

    async def discover() -> None:
        # A second /model can open while the first remote refresh is running.
        # Wait for it, then read the now-cached catalog instead of dropping
        # the new overlay's refresh entirely.
        if existing is not None and not existing.done():
            try:
                await asyncio.shield(existing)
            except (asyncio.CancelledError, OSError, TypeError, ValueError):
                pass
            if not overlay.active:
                return
        try:
            models = await asyncio.to_thread(
                catalog, discover=True, configured_only=configured_only)
        except (OSError, TypeError, ValueError):
            return
        if not overlay.active or not models:
            return
        previous = overlay.current
        overlay.options = tuple(models)
        if previous and previous in overlay.options:
            overlay.selected = overlay.options.index(previous)
        else:
            overlay.selected = (
                overlay.options.index(current)
                if current in overlay.options else 0)
        overlay.clamp_selected()
        render()

    try:
        task = asyncio.get_running_loop().create_task(discover())
    except RuntimeError:
        return
    if task_slot is not None:
        setattr(task_slot, "model_discovery_task", task)

        def clear(current: asyncio.Task[None]) -> None:
            if getattr(task_slot, "model_discovery_task", None) is current:
                setattr(task_slot, "model_discovery_task", None)

        task.add_done_callback(clear)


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
    task_slot: object | None = None,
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
        current = str(getattr(result, "data", {}).get("current", ""))
        return tree_overlay(
            rows or tree_rows_from_lines(output),
            controller, emit, refresh=refresh, current=current)
    if name == "/model":
        catalog = getattr(model_switch, "models", None)
        models = (
            tuple(catalog(configured_only=True))
            if callable(catalog) else ())
        if not models:
            return HelpOverlay(id="model", lines=output)
        index = models.index(current_model) if current_model in models else 0
        overlay = ChoiceOverlay(
            "model", "Models · Enter 切换 · Esc 取消", models, index,
            searchable=True)

        def start_discovery() -> None:
            schedule_model_discovery(
                catalog, overlay, current_model, render_overlay,
                task_slot=task_slot, configured_only=True)

        setattr(overlay, "on_open", start_discovery)
        return overlay
    # 其余命令（/status、/context、/tools、/memory …）同样走 overlay：
    # 命令输出是**临时查看**，不该写进会话记录（pi 的输出面板行为）。
    return HelpOverlay(id=f"cmd:{name}", lines=output)


__all__ = ["build_command_overlay", "schedule_model_discovery"]
