"""构建可折叠工具输出块的展示行（折叠预览 / 展开面板）。"""

from __future__ import annotations

import time

from typing import Callable, Optional, Sequence

from .stream_format import ToolOutputRecord
from .terminal_markdown import render_inline, render_markdown
from .tool_format import (
    TOOL_ARGUMENT_PREVIEW_CHARS,
    TOOL_ARGUMENT_PREVIEW_LINES,
    clip_preview,
    format_tool_arguments,
)
from .tool_lines import wrap_tool_content
from .tool_renderers import ToolResultRender
from .tui.graphemes import strip_ansi
from .tui.markdown_table import render_text_tables

__all__ = [
    "preview_lines", "block_preview_lines", "with_shell_timing",
    "expanded_panel_lines", "tool_block_lines",
]


def _is_web_tool(tool_name: str) -> bool:
    lowered = str(tool_name or "").lower()
    return any(part in lowered for part in ("search", "fetch", "browser"))


def _render_content(
    lines: list[str],
    *,
    width: int,
    enabled: bool,
    allow_separatorless: bool = False,
    markdown: bool = False,
) -> list[str]:
    rendered = render_text_tables(
        lines,
        inline=lambda cell: render_inline(cell, enabled),
        enabled=enabled,
        max_width=max(20, width - 4),
        allow_separatorless=allow_separatorless,
    )
    if markdown:
        rendered = render_markdown(
            "\n".join(rendered), enabled=enabled).splitlines()
    return rendered


def _table_cut(lines: list[str]) -> bool:
    plain = [strip_ansi(line).lstrip() for line in lines]
    return sum(line.startswith("┌") for line in plain) != sum(
        line.startswith("└") for line in plain)


def preview_lines(
    content: str,
    max_lines: int,
    *,
    width: int = 120,
    enabled: bool = False,
    tool_name: str = "",
) -> tuple[list[str], int, int]:
    """Return preview rows, visible row count, and hidden row count."""
    if not content.strip():
        return [], 0, 0
    limit = max(20, width - 4)
    web_tool = _is_web_tool(tool_name)
    rendered = _render_content(
        content.splitlines(), width=width, enabled=enabled,
        allow_separatorless=web_tool, markdown=web_tool)
    lines = wrap_tool_content("\n".join(rendered), limit)
    shown = lines[:max_lines]
    if _table_cut(shown):
        lines = wrap_tool_content(content, limit)
        shown = lines[:max_lines]
    return [f"  │ {line}" for line in shown], len(shown), max(
        0, len(lines) - len(shown))


def block_preview_lines(
    record: ToolOutputRecord,
    rendered_result: Optional[ToolResultRender],
    *,
    inline_lines: int,
    width: int,
    enabled: bool,
) -> tuple[list[str], int, int]:
    if record.tool_call.name == "read_file":
        return [], 0, len(record.content.splitlines())
    if rendered_result is None:
        return preview_lines(
            record.content, inline_lines,
            width=width, enabled=enabled, tool_name=record.tool_call.name)
    return (
        list(rendered_result.lines),
        rendered_result.visible_rows,
        rendered_result.hidden_rows,
    )


def expanded_panel_lines(
    record: ToolOutputRecord,
    *,
    width: int,
    color: bool,
    colorize_diff: Callable[[str, bool], str],
    limit_lines: int,
    limit_chars: int,
    compact: bool = False,
) -> list[str]:
    """Build the full output panel shown when a tool block is expanded."""
    if compact:
        source = record.content
        if record.tool_call.name == "write_file" and not record.is_error:
            written = record.tool_call.arguments.get("content")
            if isinstance(written, str) and written.strip():
                source = written
        if not source.strip():
            return ["  │ （无输出）"]
        content = clip_preview(
            source, limit_lines, limit_chars, "工具输出")
        if not record.is_error and record.tool_call.name == "edit_file":
            content = colorize_diff(content, color)
        web_tool = _is_web_tool(record.tool_call.name)
        rendered = _render_content(
            content.splitlines(), width=width, enabled=color,
            allow_separatorless=web_tool, markdown=web_tool)
        return [
            f"  │ {line}" for line in wrap_tool_content(
                "\n".join(rendered), max(1, width - 4))
        ]
    lines: list[str] = []
    header_prefix = (
        f"  ┌─ Tool output #{record.index} · {record.tool_call.name} ")
    lines.append(
        header_prefix + "─" * max(3, width - len(header_prefix)))
    if record.tool_call.arguments:
        lines.append("  │ Arguments")
        arguments = clip_preview(
            format_tool_arguments(record.tool_call.arguments),
            TOOL_ARGUMENT_PREVIEW_LINES,
            TOOL_ARGUMENT_PREVIEW_CHARS,
            "参数",
        )
        for line in wrap_tool_content(arguments):
            lines.append(f"  │ {line}")
        lines.append("  ├" + "─" * max(1, width - 3))
    if not record.content.strip():
        content = "（无输出）"
    else:
        content = clip_preview(
            record.content, limit_lines, limit_chars, "工具输出")
    if not record.is_error and record.tool_call.name == "edit_file":
        content = colorize_diff(content, color)
    web_tool = _is_web_tool(record.tool_call.name)
    rendered = _render_content(
        content.splitlines(), width=width, enabled=color,
        allow_separatorless=web_tool, markdown=web_tool)
    for line in wrap_tool_content(
        "\n".join(rendered), max(1, width - 4)
    ):
        lines.append(f"  │ {line}")
    lines.append("  └" + "─" * max(1, width - 3))
    return lines


def with_shell_timing(
    record: ToolOutputRecord,
    collapsed: Sequence[str],
    expanded: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if record.tool_call.name not in {"run_command", "bash", "shell", "exec"}:
        return tuple(collapsed), tuple(expanded)
    elapsed = max(
        0.0,
        (record.finished_at or time.monotonic()) - record.started_at,
    )
    timing = f"  Took {elapsed:.1f}s"
    return (*collapsed, timing), (*expanded, timing)


def tool_block_lines(
    headers: Sequence[str],
    preview: Sequence[str],
    hidden: int,
    footer_collapsed: str,
    footer_expanded: str,
    expanded_panel: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    def clean(line: str) -> str:
        return ("  " + line[4:]) if line.startswith("  │ ") else line

    collapsed = [clean(line) for line in [*headers, *preview]]
    if hidden > 0:
        collapsed.append(f"  … 另有 {hidden} 行（点击展开）")
    if footer_collapsed:
        collapsed.append(clean(footer_collapsed))
    expanded = [clean(line) for line in [*headers, *expanded_panel]]
    if footer_expanded:
        expanded.append(footer_expanded)
    return tuple(collapsed), tuple(expanded)
