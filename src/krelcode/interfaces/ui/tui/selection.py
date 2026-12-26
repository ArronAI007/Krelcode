"""Selection state for the fullscreen transcript viewport."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Literal

from .graphemes import display_width, graphemes, strip_ansi
from .mouse import MouseEvent

SelectionGranularity = Literal["character", "word", "line"]


@dataclass(frozen=True)
class SelectionPoint:
    row: int
    column: int


@dataclass(frozen=True)
class SelectionRange:
    start: SelectionPoint
    end: SelectionPoint


def _cluster_kind(cluster: str) -> str:
    if cluster.isspace():
        return "space"
    if any(char.isalnum() or char == "_" for char in cluster):
        return "word"
    return "symbol"


def selection_range_for(
    line: str,
    point: SelectionPoint,
    granularity: SelectionGranularity,
) -> SelectionRange | None:
    """Expand a source row to one word or one physical line."""
    if granularity == "character":
        return None
    plain = strip_ansi(line)
    line_width = display_width(plain)
    if granularity == "line":
        return SelectionRange(
            SelectionPoint(point.row, 0),
            SelectionPoint(point.row, max(0, line_width - 1)),
        )
    clusters = graphemes(plain)
    if not clusters:
        return None
    starts: list[int] = []
    widths: list[int] = []
    position = 0
    for cluster in clusters:
        starts.append(position)
        width = display_width(cluster)
        widths.append(width)
        position += width
    if point.column < 0 or point.column >= position:
        return None
    clicked = next(
        index for index, start in enumerate(starts)
        if start <= point.column < start + widths[index]
    )
    kind = _cluster_kind(clusters[clicked])
    first = clicked
    while first > 0 and _cluster_kind(clusters[first - 1]) == kind:
        first -= 1
    last = clicked + 1
    while last < len(clusters) and _cluster_kind(clusters[last]) == kind:
        last += 1
    start_column = starts[first]
    end_column = starts[last] if last < len(starts) else position
    return SelectionRange(
        SelectionPoint(point.row, start_column),
        SelectionPoint(point.row, max(start_column, end_column - 1)),
    )


@dataclass
class SelectionController:
    anchor: SelectionPoint | None = None
    focus: SelectionPoint | None = None
    dragged: bool = False
    granularity: SelectionGranularity = "character"
    initial_range: SelectionRange | None = None

    @property
    def active(self) -> bool:
        return self.anchor is not None

    def begin(self, point: SelectionPoint) -> None:
        self.anchor = point
        self.focus = point
        self.dragged = False
        self.granularity = "character"
        self.initial_range = None

    def begin_range(self, selection_range: SelectionRange, granularity: SelectionGranularity) -> None:
        self.anchor = selection_range.start
        self.focus = selection_range.end
        self.dragged = True
        self.granularity = granularity
        self.initial_range = selection_range

    def _expanded(self, point: SelectionPoint, line: str) -> SelectionRange | None:
        return selection_range_for(line, point, self.granularity)

    def _focus_range(self, target: SelectionRange) -> None:
        initial = self.initial_range
        if initial is None:
            return
        before_initial = (
            target.start.row < initial.start.row
            or (
                target.start.row == initial.start.row
                and target.start.column < initial.start.column
            )
        )
        if before_initial:
            self.anchor = initial.end
            self.focus = target.start
        else:
            self.anchor = initial.start
            self.focus = target.end

    def drag(
        self,
        point: SelectionPoint,
        line: str = "",
    ) -> None:
        if self.anchor is None:
            return
        target = self._expanded(point, line)
        if target is not None:
            self._focus_range(target)
        else:
            self.focus = point
        self.dragged = True

    def finish(
        self,
        point: SelectionPoint,
        line: str = "",
    ) -> bool:
        if self.anchor is None:
            return False
        target = self._expanded(point, line)
        if target is not None:
            self._focus_range(target)
        else:
            self.focus = point
        focus = self.focus
        if focus is None:
            return False
        return (
            self.dragged
            or self.anchor.row != focus.row
            or self.anchor.column != focus.column
        )

    def clear(self) -> None:
        self.anchor = None
        self.focus = None
        self.dragged = False
        self.granularity = "character"
        self.initial_range = None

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
    clock: Callable[[], float] = time.monotonic
    click_interval: float = 0.5
    _last_click: tuple[float, SelectionPoint, int, int, int] | None = field(
        default=None, init=False)

    def handle(
        self,
        event: MouseEvent,
        *,
        viewport_height: int,
        point: Callable[[MouseEvent], SelectionPoint],
        line_text: Callable[[int], str],
        is_clickable: Callable[[SelectionPoint], bool],
        scroll: Callable[[int], None],
        auto_scroll: Callable[[MouseEvent], None],
        stop_auto_scroll: Callable[[], None],
        activate: Callable[[MouseEvent], None],
        copy: Callable[[], None],
        refresh: Callable[[], None],
    ) -> bool:
        if event.button & 64:
            self._last_click = None
            stop_auto_scroll()
            scroll(-3 if event.button & 1 == 0 else 3)
            return True
        if event.y - 1 >= viewport_height:
            return True
        if event.button & 32:
            if self.selection.active:
                self._last_click = None
                target = point(event)
                self.selection.drag(target, line_text(target.row))
                auto_scroll(event)
                refresh()
            return True
        if event.is_left_click:
            stop_auto_scroll()
            target = point(event)
            line = line_text(target.row)
            word = (
                None if is_clickable(target)
                else selection_range_for(line, target, "word")
            )
            count = self._click_count(target, word)
            selected = (
                word if count == 2
                else selection_range_for(line, target, "line")
                if count == 3
                else None
            )
            if selected is not None:
                granularity: SelectionGranularity = (
                    "word" if count == 2 else "line")
                self.selection.begin_range(selected, granularity)
            else:
                self.selection.begin(target)
            refresh()
            return True
        if not event.pressed and event.button & 3 == 0:
            stop_auto_scroll()
            if not self.selection.active:
                return True
            target = point(event)
            dragged = self.selection.finish(
                target, line_text(target.row))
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

    def _click_count(
        self,
        point: SelectionPoint,
        word: SelectionRange | None,
    ) -> int:
        if word is None:
            self._last_click = None
            return 1
        now = self.clock()
        previous = self._last_click
        count = 1
        if (
            previous is not None
            and now - previous[0] <= self.click_interval
            and previous[1].row == point.row
            and previous[2] == word.start.column
            and previous[3] == word.end.column
        ):
            count = previous[4] % 3 + 1
        self._last_click = (
            now,
            point,
            word.start.column,
            word.end.column,
            count,
        )
        return count


__all__ = [
    "MouseController",
    "SelectionController",
    "SelectionGranularity",
    "SelectionPoint",
    "SelectionRange",
    "selection_range_for",
]
