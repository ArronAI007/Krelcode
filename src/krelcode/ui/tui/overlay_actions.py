"""Async actions triggered by overlay selections."""

from __future__ import annotations

import asyncio
from typing import Callable, Sequence

from .interactive import SessionTreeOverlay, TreeRow


def schedule_tree_switch(
    controller: object | None,
    index: int,
    *,
    emit: Callable[[str], None],
    refresh: Callable[[], None] = lambda: None,
) -> bool:
    """Run the existing /tree <n> command from a synchronous overlay key."""
    execute = getattr(controller, "execute_command", None)
    if not callable(execute):
        return False

    async def run() -> None:
        try:
            result = await execute(f"/tree {index}")
            for line in getattr(result, "output", ()):
                emit(f"{line}\n")
        except Exception as exc:
            emit(f"  [tree] 切换失败: {type(exc).__name__}: {exc}\n")
        finally:
            refresh()

    asyncio.get_running_loop().create_task(run())
    return True


def tree_overlay(
    rows: Sequence[TreeRow],
    controller: object | None,
    emit: Callable[[str], None],
    refresh: Callable[[], None] = lambda: None,
    current: str = "",
) -> SessionTreeOverlay:
    def select(index: int) -> None:
        schedule_tree_switch(
            controller, index, emit=emit, refresh=refresh)

    return SessionTreeOverlay(rows=tuple(rows), on_select=select, current=current)


__all__ = ["schedule_tree_switch", "tree_overlay"]
