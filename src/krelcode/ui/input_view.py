"""Bounded input dock rendering with a cursor-following line window."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence
from unicodedata import east_asian_width

from .render import DIM, RESET

MAX_INPUT_ROWS = 8
MIN_INPUT_ROWS = 3


def _display_width(text: str) -> int:
    return sum(2 if east_asian_width(ch) in "WF" else 1 for ch in text)


def _scroll_rule(direction: str, hidden: int, columns: int) -> str:
    """把隐藏行数画进边框，避免再吃掉一行输入空间。"""
    width = max(1, columns - 1)
    if hidden <= 0:
        return "─" * width
    label = f" {direction} {hidden} 行 "
    label_width = _display_width(label)
    if label_width + 2 <= width:
        left = (width - label_width) // 2
        return "─" * left + label + "─" * (width - left - label_width)
    indicator = f"─── {direction} {hidden} 行 "
    if _display_width(indicator) <= width:
        return indicator + "─" * (width - _display_width(indicator))
    return indicator[:width]


@dataclass(frozen=True)
class InputWindow:
    lines: tuple[str, ...]
    start: int
    hidden_top: int
    hidden_bottom: int
    cursor_offset: int


def build_input_window(
    text: str,
    cursor_row: int,
    *,
    max_rows: int,
) -> InputWindow:
    source = text.split("\n")
    total = len(source)
    max_rows = max(1, int(max_rows))
    cursor = max(0, min(int(cursor_row), total - 1))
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
        prefix = "" if index == 0 else "  "
        lines.append(prefix + source[index])
    cursor_offset = cursor - start
    return InputWindow(
        lines=tuple(lines),
        start=start,
        hidden_top=hidden_top,
        hidden_bottom=hidden_bottom,
        cursor_offset=cursor_offset,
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
) -> tuple[list[str], InputWindow]:
    empty = InputWindow((), 0, 0, 0, 0)
    if not visible:
        return [], empty
    max_bottom = min(14, max(6, rows // 2))
    # 与 pi 一致：输入区最多占终端高度约 30%，并给上下边框/状态行留位置。
    row_budget = max(MIN_INPUT_ROWS, rows * 3 // 10)
    reserved = 2 + (1 if status else 0)
    max_input_rows = max(
        1, min(MAX_INPUT_ROWS, row_budget, max_bottom - reserved))
    window = build_input_window(
        text, cursor_row, max_rows=max_input_rows)
    top_rule = _scroll_rule("↑", window.hidden_top, columns)
    bottom_rule = _scroll_rule("↓", window.hidden_bottom, columns)
    if color:
        top_rule = f"{DIM}{top_rule}{RESET}"
        bottom_rule = f"{DIM}{bottom_rule}{RESET}"
    result = [*panels, top_rule, *window.lines, bottom_rule]
    if status:
        rendered = f"  {status}"
        if color:
            rendered = f"{DIM}{rendered}{RESET}"
        result.append(rendered)
    result.extend(suggestions[:max(0, max_bottom - len(result))])
    if len(result) > max_bottom:
        # 先丢弃底部 dock 上方最早的 panel，保住输入框上下边框。
        drop = min(len(result) - max_bottom, len(panels))
        result = result[drop:]
        if len(result) > max_bottom:
            result = result[-max_bottom:]
    return result, window


__all__ = [
    "InputWindow",
    "MAX_INPUT_ROWS",
    "build_bottom_lines",
    "build_input_window",
]
