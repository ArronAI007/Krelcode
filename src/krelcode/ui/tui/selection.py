"""Selection state for the fullscreen transcript viewport."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from .mouse import MouseEvent


@dataclass(frozen=True)
class SelectionPoint:
    row: int
    column: int


@dataclass
class SelectionController:
    anchor: SelectionPoint | None = None
    focus: SelectionPoint | None = None
    dragged: bool = False

    @property
    def active(self) -> bool:
        return self.anchor is not None

    def begin(self, point: SelectionPoint) -> None:
        self.anchor = point
        self.focus = point
        self.dragged = False

    def drag(self, point: SelectionPoint) -> None:
        if self.anchor is None:
            return
        self.focus = point
        self.dragged = True

    def finish(self, point: SelectionPoint) -> bool:
        if self.anchor is None:
            return False
        self.focus = point
        return self.dragged

    def clear(self) -> None:
        self.anchor = None
        self.focus = None
        self.dragged = False

    def ordered(self) -> tuple[SelectionPoint, SelectionPoint] | None:
        if self.anchor is None or self.focus is None:
            return None
        first, second = sorted(
            (self.anchor, self.focus),
            key=lambda point: (point.row, point.column),
        )
        return first, second




@dataclass
class MouseController:
    """Route wheel/click/drag events into a SelectionController."""

    selection: SelectionController

    def handle(
        self,
        event: MouseEvent,
        *,
        viewport_height: int,
        point: Callable[[MouseEvent], SelectionPoint],
        scroll: Callable[[int], None],
        activate: Callable[[MouseEvent], None],
        copy: Callable[[], None],
        refresh: Callable[[], None],
    ) -> bool:
        if event.button & 64:
            scroll(-3 if event.button & 1 == 0 else 3)
            return True
        if event.y - 1 >= viewport_height:
            return True
        if event.button & 32:
            if self.selection.active:
                self.selection.drag(point(event))
                refresh()
            return True
        if event.is_left_click:
            self.selection.begin(point(event))
            return True
        if not event.pressed and event.button & 3 == 0:
            if not self.selection.active:
                return True
            dragged = self.selection.finish(point(event))
            if dragged:
                # 复制后**保留**选区高亮：用户要看得见自己选了什么。
                # 清除时机：再次按下（新选区）、滚动、输入、或显式 clear。
                refresh()
                copy()
            else:
                activate(event)
                self.selection.clear()
                refresh()
            return True
        return True


__all__ = ["MouseController", "SelectionController", "SelectionPoint"]
