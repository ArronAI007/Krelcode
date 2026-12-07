"""Visual line layout for the terminal editor.

This mirrors pi's Editor layout: logical lines are wrapped by terminal
columns, and the cursor stays attached to a visual row.  It is deliberately
pure so the alt-screen renderer and tests can share it without terminal I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from unicodedata import east_asian_width


def display_width(text: str) -> int:
    return sum(2 if east_asian_width(char) in "WF" else 1 for char in text)


@dataclass(frozen=True)
class EditorRow:
    text: str
    logical_row: int
    start_index: int
    end_index: int


@dataclass(frozen=True)
class EditorLayout:
    rows: tuple[EditorRow, ...]
    cursor_row: int
    cursor_column: int


def _column_to_index(line: str, column: int) -> int:
    width = 0
    for index, char in enumerate(line):
        next_width = width + display_width(char)
        if next_width > column:
            return index
        width = next_width
    return len(line)


def _wrap_line(line: str, logical_row: int, width: int) -> list[EditorRow]:
    if not line:
        return [EditorRow("", logical_row, 0, 0)]
    width = max(1, width)
    rows: list[EditorRow] = []
    start_index = 0
    current = ""
    current_width = 0
    for index, char in enumerate(line):
        char_width = display_width(char)
        if current and current_width + char_width > width:
            rows.append(EditorRow(current, logical_row, start_index, index))
            start_index = index
            current = ""
            current_width = 0
        if not current and char_width > width:
            rows.append(EditorRow(char, logical_row, index, index + 1))
            start_index = index + 1
            continue
        current += char
        current_width += char_width
    if current or not rows:
        rows.append(EditorRow(current, logical_row, start_index, len(line)))
    return rows


def layout_text(
    text: str,
    cursor_row: int,
    cursor_column: int,
    *,
    width: int,
) -> EditorLayout:
    """Return wrapped rows plus the visual cursor position."""
    logical = text.split("\n")
    logical_cursor = max(0, min(int(cursor_row), len(logical) - 1))
    cursor_index = _column_to_index(logical[logical_cursor], max(0, cursor_column))
    rows: list[EditorRow] = []
    cursor_visual = 0
    cursor_offset = 0
    for row_index, line in enumerate(logical):
        line_rows = _wrap_line(line, row_index, width)
        if row_index == logical_cursor:
            for visual_index, row in enumerate(line_rows):
                if row.start_index <= cursor_index < row.end_index:
                    cursor_visual = len(rows) + visual_index
                    cursor_offset = display_width(
                        line[row.start_index:cursor_index])
                    break
                if cursor_index == row.end_index and visual_index == len(line_rows) - 1:
                    cursor_visual = len(rows) + visual_index
                    cursor_offset = display_width(line[row.start_index:cursor_index])
                    break
        rows.extend(line_rows)
    return EditorLayout(tuple(rows), cursor_visual, cursor_offset)


__all__ = [
    "EditorLayout",
    "EditorRow",
    "display_width",
    "layout_text",
]
