"""Terminal table renderer for Markdown pipe tables."""

from __future__ import annotations

import re
from typing import Callable, Optional, Sequence

from .graphemes import clip_columns, display_width, wrap_columns

__all__ = [
    "is_table_row",
    "is_table_separator",
    "parse_cells",
    "render_table_block",
    "render_text_tables",
]

_DIM = "\x1b[2m"
_BOLD = "\x1b[1m"
_RESET = "\x1b[0m"
_ALIGN_CELL_RE = re.compile(r"^:?-+:?$")


def parse_cells(line: str) -> list[str]:
    value = line.strip()
    if value.startswith("|"):
        value = value[1:]
    if value.endswith("|") and not value.endswith("\\|"):
        value = value[:-1]
    cells: list[str] = []
    current: list[str] = []
    escaped = False
    for char in value:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "|":
            cells.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    cells.append("".join(current).strip())
    return cells


def is_table_row(line: str) -> bool:
    stripped = line.strip()
    return bool(
        stripped
        and "|" in line
        and not stripped.startswith(("#", ">", "```", "~~~"))
        and not is_table_separator(line)
    )


def _alignments(line: str) -> Optional[list[str]]:
    if "|" not in line:
        return None
    cells = parse_cells(line)
    if not cells:
        return None
    aligns: list[str] = []
    for cell in cells:
        token = cell.replace(" ", "")
        if not _ALIGN_CELL_RE.fullmatch(token):
            return None
        if token.startswith(":") and token.endswith(":"):
            aligns.append("center")
        elif token.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def is_table_separator(line: str) -> bool:
    return _alignments(line) is not None


def _style(text: str, enabled: bool, code: str) -> str:
    if not enabled or not text:
        return text
    return f"{code}{text}{_RESET}"


def _pad_cell(text: str, width: int, align: str) -> str:
    visible = display_width(text)
    if visible > width:
        text = clip_columns(text, 0, width)
        visible = display_width(text)
    padding = max(0, width - visible)
    if align == "right":
        return " " * padding + text
    if align == "center":
        left = padding // 2
        return " " * left + text + " " * (padding - left)
    return text + " " * padding


def _border(left: str, middle: str, right: str, widths: Sequence[int],
            enabled: bool) -> str:
    return _style(
        left + middle.join("─" * (width + 2) for width in widths) + right,
        enabled,
        _DIM,
    )


def render_table_block(
    lines: Sequence[str],
    *,
    inline: Callable[[str], str],
    enabled: bool,
    max_width: int,
) -> Optional[list[str]]:
    if len(lines) < 2:
        return None
    aligns = _alignments(lines[1])
    if aligns is None:
        return None
    return _render_table_data(
        parse_cells(lines[0]),
        aligns,
        [parse_cells(line) for line in lines[2:]],
        inline=inline,
        enabled=enabled,
        max_width=max_width,
    )


def _render_table_data(
    raw_header: Sequence[str],
    raw_aligns: Sequence[str],
    raw_rows: Sequence[Sequence[str]],
    *,
    inline: Callable[[str], str],
    enabled: bool,
    max_width: int,
) -> Optional[list[str]]:
    header = list(raw_header)
    aligns = list(raw_aligns)
    rows = [list(row) for row in raw_rows]
    columns = max(
        [len(header), len(aligns)]
        + [len(row) for row in rows]
    )
    if columns <= 0:
        return None
    header += [""] * (columns - len(header))
    aligns += ["left"] * (columns - len(aligns))
    for row in rows:
        row += [""] * (columns - len(row))
    rendered_header = [inline(cell) for cell in header]
    rendered_rows = [[inline(cell) for cell in row] for row in rows]
    widths = [2] * columns
    for row in [rendered_header, *rendered_rows]:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], display_width(cell))
    max_width = max(20, int(max_width))
    available = max_width - (3 * columns + 1)
    if available < columns * 2:
        return None
    natural = list(widths)
    if sum(natural) > available:
        base = [max(2, min(width, 8)) for width in natural]
        if sum(base) > available:
            widths = [
                max(2, (available * width) // max(1, sum(base)))
                for width in base
            ]
            while sum(widths) > available:
                index = max(range(columns), key=lambda item: widths[item])
                if widths[index] <= 2:
                    break
                widths[index] -= 1
        else:
            widths = base
        extra = max(0, available - sum(widths))
        # 先保证较短列完整显示（如 License / 是否自托管），再分配长文本列。
        for index in sorted(range(columns), key=lambda item: natural[item]):
            if natural[index] > 10:
                break
            add = min(natural[index] - widths[index], extra)
            if add > 0:
                widths[index] += add
                extra -= add
            if extra <= 0:
                break
        deficits = [max(0, natural[i] - widths[i]) for i in range(columns)]
        deficit_total = sum(deficits)
        if deficit_total and extra:
            for index in range(columns):
                widths[index] += (extra * deficits[index]) // deficit_total
        while sum(widths) < available:
            candidates = [
                index for index in range(columns)
                if widths[index] < natural[index]
            ]
            if not candidates:
                break
            index = max(
                candidates,
                key=lambda item: natural[item] - widths[item],
            )
            widths[index] += 1
        while sum(widths) > available:
            index = max(range(columns), key=lambda item: widths[item])
            if widths[index] <= 2:
                break
            widths[index] -= 1

    def render_row(cells: Sequence[str], *, header_row: bool = False) -> list[str]:
        wrapped: list[list[str]] = []
        for index, cell in enumerate(cells):
            value = cell
            if header_row and enabled and value:
                value = f"{_BOLD}{value}{_RESET}"
            wrapped.append(wrap_columns(value, widths[index]))
        height = max(len(parts) for parts in wrapped)
        out: list[str] = []
        for row_index in range(height):
            pieces = [
                _pad_cell(
                    wrapped[index][row_index]
                    if row_index < len(wrapped[index]) else "",
                    widths[index],
                    aligns[index],
                )
                for index in range(columns)
            ]
            out.append("│ " + " │ ".join(pieces) + " │")
        return out

    output = [_border("┌", "┬", "┐", widths, enabled)]
    output.extend(render_row(rendered_header, header_row=True))
    if rendered_rows:
        output.append(_border("├", "┼", "┤", widths, enabled))
        for row in rendered_rows:
            output.extend(render_row(row))
    output.append(_border("└", "┴", "┘", widths, enabled))
    return output


def _is_pipe_text_row(line: str) -> bool:
    stripped = line.strip()
    if not stripped or "|" not in line:
        return False
    if stripped.startswith(("#", ">", "```", "~~~")):
        return False
    cells = parse_cells(line)
    return len(cells) >= 2 and any(cell.strip() for cell in cells)


def render_text_tables(
    lines: Sequence[str],
    *,
    inline: Callable[[str], str],
    enabled: bool,
    max_width: int,
    allow_separatorless: bool = True,
) -> list[str]:
    """Render pipe tables embedded in plain tool output text.

    Search tool snippets often contain table rows without a Markdown
    separator row (e.g. ``Benchmark | Old | New`` followed by a data row),
    so repeated pipe rows with matching column counts are treated as a
    table; a standalone pipe header with three or more columns is rendered
    as a single-row header table.
    """
    output: list[str] = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        if (
            is_table_row(line)
            and index + 1 < total
            and is_table_separator(lines[index + 1])
        ):
            end = index + 2
            while end < total and is_table_row(lines[end]):
                end += 1
            block = render_table_block(
                lines[index:end],
                inline=inline,
                enabled=enabled,
                max_width=max_width,
            )
            if block is not None:
                output.extend(block)
                index = end
                continue
        if allow_separatorless and _is_pipe_text_row(line):
            end = index
            rows: list[list[str]] = []
            while end < total and _is_pipe_text_row(lines[end]):
                rows.append(parse_cells(lines[end]))
                end += 1
            columns = len(rows[0])
            same_shape = (
                len(rows) >= 2
                and columns >= 2
                and all(len(row) == columns for row in rows)
            )
            standalone_header = (
                len(rows) == 1
                and columns >= 3
                and (
                    line.strip().startswith("|")
                    or line.strip().endswith("|")
                )
            )
            if same_shape or standalone_header:
                block = _render_table_data(
                    rows[0],
                    ["left"] * columns,
                    rows[1:] if same_shape else [],
                    inline=inline,
                    enabled=enabled,
                    max_width=max_width,
                )
                if block is not None:
                    output.extend(block)
                    index = end
                    continue
        output.append(line)
        index += 1
    return output
