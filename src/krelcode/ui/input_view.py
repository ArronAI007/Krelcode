"""Bounded input dock rendering with a cursor-following line window."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .render import DIM, RESET

MAX_INPUT_ROWS = 8
MAX_INPUT_MARKERS = 2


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
    if hidden_top:
        lines.append(f"  … ↑ {hidden_top} 行")
    for index in range(start, end):
        prefix = "" if index == 0 else "  "
        lines.append(prefix + source[index])
    if hidden_bottom:
        lines.append(f"  … ↓ {hidden_bottom} 行")
    cursor_offset = (1 if hidden_top else 0) + (cursor - start)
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
    max_input_rows = max(1, min(MAX_INPUT_ROWS, max_bottom - 4))
    window = build_input_window(
        text, cursor_row, max_rows=max_input_rows)
    rule = "─" * max(1, columns - 1)
    if color:
        rule = f"{DIM}{rule}{RESET}"
    result = [*panels, rule, *window.lines, rule]
    if status:
        rendered = f"  {status}"
        if color:
            rendered = f"{DIM}{rendered}{RESET}"
        result.append(rendered)
    result.extend(suggestions[:max(0, max_bottom - len(result))])
    return result[-max_bottom:], window


__all__ = [
    "InputWindow",
    "MAX_INPUT_ROWS",
    "build_bottom_lines",
    "build_input_window",
]
