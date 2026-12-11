"""Visual line layout for the terminal editor.

This mirrors pi's Editor layout: logical lines are wrapped by terminal
columns, and the cursor stays attached to a visual row.  It is deliberately
pure so the alt-screen renderer and tests can share it without terminal I/O.
"""

from __future__ import annotations

from dataclasses import dataclass

from .graphemes import display_width, graphemes


@dataclass(frozen=True)
class EditorRow:
    text: str
    logical_row: int
    start_index: int
    end_index: int
    prefix_width: int = 0


@dataclass(frozen=True)
class EditorLayout:
    rows: tuple[EditorRow, ...]
    cursor_row: int
    cursor_column: int


def _column_to_index(line: str, column: int) -> int:
    width = 0
    index = 0
    for cluster in graphemes(line):
        next_width = width + display_width(cluster)
        if next_width > column:
            return index
        width = next_width
        index += len(cluster)
    return len(line)


def _wrap_line(
    line: str,
    logical_row: int,
    width: int,
    *,
    hanging_indent: int = 0,
    initial_indent: int = 0,
) -> list[EditorRow]:
    if not line:
        return [EditorRow("", logical_row, 0, 0)]
    width = max(1, width)
    hanging_indent = max(0, min(hanging_indent, width - 1))
    initial_indent = max(0, min(initial_indent, width - 1))
    if initial_indent + display_width(line) <= width:
        return [EditorRow(line, logical_row, 0, len(line))]

    segments: list[tuple[str, int, int, int]] = []
    index = 0
    for cluster in graphemes(line):
        end = index + len(cluster)
        segments.append((cluster, index, end, display_width(cluster)))
        index = end

    rows: list[EditorRow] = []
    chunk_start = 0
    current_width = initial_indent
    wrap_index = -1
    wrap_width = 0
    first_visual_row = True

    def append_row(start: int, end: int, *, first: bool) -> None:
        prefix = initial_indent if first else hanging_indent
        prefix_text = " " * prefix
        rows.append(EditorRow(
            prefix_text + line[start:end],
            logical_row,
            start,
            end,
            prefix_width=prefix,
        ))

    for position, (cluster, start, end, cluster_width) in enumerate(segments):
        effective_width = (
            max(1, width - initial_indent)
            if first_visual_row
            else max(1, width - hanging_indent)
        )
        if current_width + cluster_width > effective_width:
            if (
                wrap_index >= 0
                and current_width - wrap_width + cluster_width
                <= effective_width
            ):
                append_row(
                    chunk_start, wrap_index, first=first_visual_row)
                chunk_start = wrap_index
                current_width = (
                    hanging_indent + current_width - wrap_width)
                first_visual_row = False
            elif chunk_start < start:
                append_row(chunk_start, start, first=first_visual_row)
                chunk_start = start
                current_width = hanging_indent
                first_visual_row = False
            wrap_index = -1
            wrap_width = 0

        if cluster_width > effective_width:
            if chunk_start < start:
                append_row(chunk_start, start, first=first_visual_row)
            append_row(start, end, first=False)
            chunk_start = end
            current_width = hanging_indent
            first_visual_row = False
            wrap_index = -1
            continue

        current_width += cluster_width
        next_item = (
            segments[position + 1]
            if position + 1 < len(segments) else None
        )
        if next_item is not None:
            next_cluster = next_item[0]
            is_space = cluster.isspace()
            next_space = next_cluster.isspace()
            if is_space and not next_space:
                wrap_index = next_item[1]
                wrap_width = current_width
            elif not is_space and not next_space and (
                _is_cjk(cluster) or _is_cjk(next_cluster)
            ):
                wrap_index = next_item[1]
                wrap_width = current_width

    if chunk_start < len(line) or not rows:
        append_row(chunk_start, len(line), first=first_visual_row)
    return rows


def _is_cjk(cluster: str) -> bool:
    if not cluster:
        return False
    value = ord(cluster[0])
    return (
        0x2E80 <= value <= 0x9FFF
        or 0xAC00 <= value <= 0xD7AF
        or 0xF900 <= value <= 0xFAFF
        or 0x3040 <= value <= 0x30FF
    )


def layout_text(
    text: str,
    cursor_row: int,
    cursor_column: int,
    *,
    width: int,
    continuation_indent: int = 0,
    initial_indent: int = 0,
) -> EditorLayout:
    """Return wrapped rows plus the visual cursor position."""
    logical = text.split("\n")
    logical_cursor = max(0, min(int(cursor_row), len(logical) - 1))
    cursor_index = _column_to_index(logical[logical_cursor], max(0, cursor_column))
    rows: list[EditorRow] = []
    cursor_visual = 0
    cursor_offset = 0
    for row_index, line in enumerate(logical):
        line_rows = _wrap_line(
            line,
            row_index,
            width,
            hanging_indent=continuation_indent,
            initial_indent=initial_indent,
        )
        if row_index == logical_cursor:
            for visual_index, row in enumerate(line_rows):
                if row.start_index <= cursor_index < row.end_index:
                    cursor_visual = len(rows) + visual_index
                    cursor_offset = (
                        row.prefix_width
                        + display_width(line[row.start_index:cursor_index])
                    )
                    break
                if cursor_index == row.end_index and visual_index == len(line_rows) - 1:
                    cursor_visual = len(rows) + visual_index
                    cursor_offset = (
                        row.prefix_width
                        + display_width(line[row.start_index:cursor_index])
                    )
                    break
        rows.extend(line_rows)
    return EditorLayout(tuple(rows), cursor_visual, cursor_offset)


def cursor_index_for_visual(
    layout: EditorLayout,
    text: str,
    visual_row: int,
    column: int,
) -> int | None:
    """Map a visual screen cell back to a Python index in ``text``."""
    if visual_row < 0 or visual_row >= len(layout.rows):
        return None
    target = layout.rows[visual_row]
    logical = text.split("\n")
    line = logical[target.logical_row]
    local_column = max(0, column - target.prefix_width)
    offset = 0
    used = 0
    for cluster in graphemes(line[target.start_index:target.end_index]):
        cluster_width = display_width(cluster)
        if used + cluster_width > local_column:
            break
        used += cluster_width
        offset += len(cluster)
    line_start = sum(
        len(part) + 1 for part in logical[:target.logical_row])
    return min(
        len(text),
        line_start + target.start_index + offset,
    )


__all__ = [
    "EditorLayout",
    "EditorRow",
    "cursor_index_for_visual",
    "display_width",
    "layout_text",
]
