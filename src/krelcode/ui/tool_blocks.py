"""构建可折叠工具输出块的展示行（折叠预览 / 展开面板）。"""

from __future__ import annotations

from typing import Callable, Sequence

from .stream_format import ToolOutputRecord
from .tool_format import (
    TOOL_ARGUMENT_PREVIEW_CHARS,
    TOOL_ARGUMENT_PREVIEW_LINES,
    clip_preview,
    format_tool_arguments,
)
from .tool_lines import wrap_tool_content

__all__ = ["preview_lines", "expanded_panel_lines", "tool_block_lines"]


def preview_lines(
    content: str,
    max_lines: int,
) -> tuple[list[str], int, int]:
    """Return preview rows, visible row count, and hidden row count."""
    if not content.strip():
        return [], 0, 0
    lines = wrap_tool_content(content)
    shown = lines[:max_lines]
    return [f"  │ {line}" for line in shown], len(shown), max(
        0, len(lines) - len(shown))


def expanded_panel_lines(
    record: ToolOutputRecord,
    *,
    width: int,
    color: bool,
    colorize_diff: Callable[[str, bool], str],
    limit_lines: int,
    limit_chars: int,
) -> list[str]:
    """Build the full output panel shown when a tool block is expanded."""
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
    for line in wrap_tool_content(content):
        lines.append(f"  │ {line}")
    lines.append("  └" + "─" * max(1, width - 3))
    return lines


def tool_block_lines(
    headers: Sequence[str],
    preview: Sequence[str],
    hidden: int,
    footer_collapsed: str,
    footer_expanded: str,
    expanded_panel: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    collapsed = [*headers, *preview]
    if hidden > 0:
        collapsed.append(f"  │ … 另有 {hidden} 行（点击展开）")
    collapsed.append(footer_collapsed)
    expanded = [*headers, *expanded_panel, footer_expanded]
    return tuple(collapsed), tuple(expanded)
