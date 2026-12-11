"""Grapheme-safe formatting for tool arguments and bounded previews."""

from __future__ import annotations

import json
import textwrap
from typing import Mapping

from .tui.graphemes import strip_ansi, truncate_columns

TOOL_ARGUMENT_INLINE_LIMIT = 100
TOOL_ARGUMENT_PREVIEW_LINES = 8
TOOL_ARGUMENT_PREVIEW_CHARS = 1200


def format_json_value(value: object) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    except (TypeError, ValueError):
        return repr(value)


def clip_preview(
    text: str,
    max_lines: int,
    max_chars: int,
    label: str,
) -> str:
    normalized = text.rstrip("\n")
    lines = normalized.splitlines()
    if not lines:
        return "（空）"
    clipped = "\n".join(lines[:max_lines])
    truncated = len(lines) > max_lines
    if len(clipped) > max_chars:
        clipped = truncate_columns(clipped, max_chars).rstrip()
        truncated = True
    if truncated:
        clipped += (
            f"\n…（{label}已截断，共 {len(lines)} 行 / "
            f"{len(normalized)} 字符）"
        )
    return clipped


def truncate_text(text: str, limit: int) -> str:
    printable = "".join(
        char for char in strip_ansi(text)
        if char.isprintable() or char == "\t"
    )
    return truncate_columns(printable, limit)


def format_tool_arguments(arguments: Mapping[str, object]) -> str:
    if not arguments:
        return ""
    inline = ", ".join(
        f"{key}={format_json_value(value)}"
        for key, value in arguments.items()
    )
    has_multiline = any(
        isinstance(value, str) and "\n" in value
        for value in arguments.values()
    )
    if not has_multiline and len(inline) <= TOOL_ARGUMENT_INLINE_LIMIT:
        return inline
    lines: list[str] = []
    for key, value in arguments.items():
        if isinstance(value, str) and "\n" in value:
            lines.append(f"{key}:")
            preview = clip_preview(
                value,
                TOOL_ARGUMENT_PREVIEW_LINES,
                TOOL_ARGUMENT_PREVIEW_CHARS,
                "参数",
            )
            lines.extend(f"  {line}" for line in preview.splitlines())
            continue
        rendered = f"{key}={format_json_value(value)}"
        lines.extend(textwrap.wrap(
            rendered,
            width=TOOL_ARGUMENT_INLINE_LIMIT - 8,
            subsequent_indent="    ",
            break_long_words=True,
            break_on_hyphens=False,
        ) or [rendered])
    return "\n".join(lines)


__all__ = [
    "TOOL_ARGUMENT_INLINE_LIMIT",
    "TOOL_ARGUMENT_PREVIEW_CHARS",
    "TOOL_ARGUMENT_PREVIEW_LINES",
    "clip_preview",
    "format_json_value",
    "format_tool_arguments",
    "truncate_text",
]
