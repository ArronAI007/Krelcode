"""Bounded input dock rendering with a cursor-following line window."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Optional, Sequence

from .render import DIM, RESET
from .role_style import ROLE_USER, paint_role_line
from .tui.editor_layout import display_width, layout_text
from .tui.graphemes import render_cursor, strip_ansi, truncate_columns
from .tui.mouse import MouseEvent
from .tui.text import hanging_indent

MIN_INPUT_ROWS = 5
MAX_SUGGESTION_ROWS = 5


def _scroll_rule(direction: str, hidden: int, columns: int) -> str:
    """把隐藏行数画进边框，避免再吃掉一行输入空间。"""
    width = max(1, columns - 1)
    if hidden <= 0:
        return "─" * width
    label = f" {direction} {hidden} 行 "
    label_width = display_width(label)
    if label_width + 2 <= width:
        left = (width - label_width) // 2
        return "─" * left + label + "─" * (width - left - label_width)
    indicator = f"─── {direction} {hidden} 行 "
    if display_width(indicator) <= width:
        return indicator + "─" * (width - display_width(indicator))
    return truncate_columns(indicator, width)


@dataclass(frozen=True)
class InputWindow:
    lines: tuple[str, ...]
    start: int
    hidden_top: int
    hidden_bottom: int
    cursor_offset: int
    cursor_column: int = 0
    top_index: int = 0


def build_input_window(
    text: str,
    cursor_row: int,
    *,
    max_rows: int,
    cursor_column: Optional[int] = None,
    columns: Optional[int] = None,
) -> InputWindow:
    max_rows = max(1, int(max_rows))
    if columns is not None:
        plain_text = strip_ansi(text)
        logical_lines = plain_text.split("\n")
        logical_cursor = max(0, min(int(cursor_row), len(logical_lines) - 1))
        if cursor_column is None:
            cursor_column = display_width(logical_lines[logical_cursor])
        prompt_indent = hanging_indent(
            plain_text.split("\n", 1)[0])
        layout = layout_text(
            plain_text,
            cursor_row,
            cursor_column,
            width=max(1, columns - 1),
            continuation_indent=prompt_indent,
        )
        source = [row.text for row in layout.rows]
        cursor = layout.cursor_row
        cursor_column = layout.cursor_column
    else:
        source = text.split("\n")
        cursor = max(0, min(int(cursor_row), len(source) - 1))
        if cursor_column is None:
            cursor_column = 0
    total = len(source)
    if total <= max_rows:
        start = 0
        end = total
    else:
        start = max(0, min(cursor - max_rows // 2, total - max_rows))
        end = start + max_rows
        if cursor < start:
            start = cursor
            end = min(total, start + max_rows)
        elif cursor >= end:
            end = cursor + 1
            start = max(0, end - max_rows)
    hidden_top = start
    hidden_bottom = total - end
    lines: list[str] = []
    for index in range(start, end):
        if columns is not None:
            lines.append(source[index])
        else:
            prefix = "" if index == 0 else "  "
            lines.append(prefix + source[index])
    cursor_offset = cursor - start
    return InputWindow(
        lines=tuple(lines),
        start=start,
        hidden_top=hidden_top,
        hidden_bottom=hidden_bottom,
        cursor_offset=cursor_offset,
        cursor_column=max(0, int(cursor_column)),
    )


def build_bottom_lines(
    *,
    text: str,
    cursor_row: int,
    panels: Sequence[str],
    status: str,
    suggestions: Sequence[str],
    columns: int,
    rows: int,
    color: bool,
    visible: bool,
    cursor_column: Optional[int] = None,
) -> tuple[list[str], InputWindow]:
    empty = InputWindow((), 0, 0, 0, 0)
    if not visible:
        return [], empty
    # pi Editor: max(5, floor(rows * 30%)), 不设额外硬上限。
    max_bottom = min(max(7, rows // 2), max(7, rows - 1))
    row_budget = max(MIN_INPUT_ROWS, rows * 3 // 10)
    reserved = 2 + (1 if status else 0)
    max_input_rows = max(1, min(row_budget, max_bottom - reserved))
    window = build_input_window(
        text,
        cursor_row,
        max_rows=max_input_rows,
        cursor_column=cursor_column,
        columns=columns,
    )
    top_rule = _scroll_rule("↑", window.hidden_top, columns)
    bottom_rule = _scroll_rule("↓", window.hidden_bottom, columns)
    if color:
        top_rule = f"{DIM}{top_rule}{RESET}"
        bottom_rule = f"{DIM}{bottom_rule}{RESET}"
    fixed_rows = 2 + len(window.lines) + (1 if status else 0)
    menu_budget = max(0, max_bottom - fixed_rows)
    menu = list(suggestions[:min(MAX_SUGGESTION_ROWS, menu_budget)])
    panel_budget = max(0, max_bottom - fixed_rows - len(menu))
    shown_panels = list(panels[-panel_budget:]) if panel_budget else []
    visible_input = list(window.lines)
    if color:
        visible_input = [
            paint_role_line(
                line, ROLE_USER, color=True, width=max(1, columns))
            for line in visible_input
        ]
    if 0 <= window.cursor_offset < len(visible_input):
        visible_input[window.cursor_offset] = render_cursor(
            visible_input[window.cursor_offset],
            window.cursor_column,
        )
    result = [
        *shown_panels, top_rule, *visible_input, bottom_rule, *menu,
    ]
    if status:
        rendered = f"  {status}"
        if color:
            rendered = f"{DIM}{rendered}{RESET}"
        result.append(rendered)
    input_top = len(shown_panels) + 1
    window = replace(
        window, top_index=max(1, input_top))
    return result, window


class InputClickMixin:
    """Give AltScreenPrompt a visual input hit-test without growing alt_screen."""

    surface: Any

    def input_click(self, event: MouseEvent) -> Optional[tuple[int, int]]:
        if not event.is_left_click:
            return None
        surface = self.surface
        if not surface.input_visible:
            return None
        rows, columns = _terminal_size()
        bottom = surface._bottom_lines(columns)
        window = surface._input_window
        top = rows - len(bottom) + window.top_index
        row = event.y - 1 - top
        if row < 0 or row >= len(window.lines):
            return None
        return row, max(0, event.x - 1)


def _terminal_size() -> tuple[int, int]:
    import shutil

    size = shutil.get_terminal_size((80, 24))
    return size.lines, size.columns


__all__ = [
    "InputClickMixin",
    "InputWindow",
    "MAX_SUGGESTION_ROWS",
    "build_bottom_lines",
    "build_input_window",
]
