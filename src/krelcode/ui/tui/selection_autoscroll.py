"""Timer-driven selection scrolling for the fullscreen transcript."""

from __future__ import annotations

import asyncio
import threading
from typing import Callable, Optional

from .mouse import MouseEvent
from .selection import SelectionController, SelectionPoint
from .viewport import Viewport


class SelectionAutoScrollMixin:
    """Host provides transcript viewport, point mapping and rendering."""

    selection: SelectionController
    viewport: Viewport
    _active: bool
    _viewport_height: int
    _clipboard_loop: Optional[asyncio.AbstractEventLoop]

    def _selection_autoscroll_init(self) -> None:
        self._selection_autoscroll_timer: Optional[threading.Timer] = None
        self._selection_autoscroll_direction = 0
        self._selection_autoscroll_pointer: Optional[MouseEvent] = None
        self._selection_autoscroll_lock = threading.Lock()

    def _point_for_event(self, event: MouseEvent) -> SelectionPoint:
        raise NotImplementedError

    def _selection_source_line(self, row: int) -> str:
        raise NotImplementedError

    def render(self, *, force: bool = False) -> None:
        raise NotImplementedError

    def _update_selection_autoscroll(self, event: MouseEvent) -> None:
        if not self.selection.active:
            self._stop_selection_autoscroll()
            return
        direction = (
            -1 if event.y <= 1
            else 1 if event.y >= self._viewport_height
            else 0
        )
        self._selection_autoscroll_pointer = event
        self._selection_autoscroll_direction = direction
        if direction == 0:
            self._stop_selection_autoscroll()
            return
        with self._selection_autoscroll_lock:
            if self._selection_autoscroll_timer is not None:
                return
            timer = threading.Timer(
                0.05, self._selection_autoscroll_tick)
            timer.daemon = True
            self._selection_autoscroll_timer = timer
            timer.start()

    def _selection_autoscroll_tick(self) -> None:
        with self._selection_autoscroll_lock:
            self._selection_autoscroll_timer = None
        if (
            not self._active
            or not self.selection.active
            or self._selection_autoscroll_direction == 0
            or self._selection_autoscroll_pointer is None
        ):
            return

        def advance() -> None:
            if (
                not self._active
                or not self.selection.active
                or self._selection_autoscroll_direction == 0
                or self._selection_autoscroll_pointer is None
            ):
                return
            before = self.viewport.top
            self.viewport.scroll_by(self._selection_autoscroll_direction)
            if self.viewport.top == before:
                self._stop_selection_autoscroll()
                return
            point = self._point_for_event(
                self._selection_autoscroll_pointer)
            self.selection.drag(
                point, self._selection_source_line(point.row))
            self.render()
            self._arm_selection_autoscroll()

        self._dispatch_ui(advance)

    def _arm_selection_autoscroll(self) -> None:
        pointer = self._selection_autoscroll_pointer
        direction = self._selection_autoscroll_direction
        if pointer is None or direction == 0:
            return
        self._update_selection_autoscroll(pointer)

    def _stop_selection_autoscroll(self) -> None:
        self._selection_autoscroll_direction = 0
        self._selection_autoscroll_pointer = None
        with self._selection_autoscroll_lock:
            timer = self._selection_autoscroll_timer
            self._selection_autoscroll_timer = None
        if timer is not None:
            timer.cancel()

    def _dispatch_ui(self, callback: Callable[[], None]) -> None:
        loop = self._clipboard_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(callback)
        else:
            callback()


__all__ = ["SelectionAutoScrollMixin"]
