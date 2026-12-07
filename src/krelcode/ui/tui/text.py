"""Terminal text measurement and width-aware wrapping primitives."""

from __future__ import annotations

import re

from ..prompt_writer import _display_width
from ..render import RESET


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_HANGING_PREFIX = re.compile(r"^([ \t]*[⏺⎿❯•·✻]?[ \t]?)")


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def visible_width(text: str) -> int:
    return _display_width(text)


def hanging_indent(text: str) -> int:
    match = _HANGING_PREFIX.match(text)
    return min(4, _display_width(match.group(1)) if match else 0)


def wrap_line(text: str, width: int) -> list[str]:
    """Wrap one logical line to ``width`` display columns (CJK-aware)."""
    if width <= 0:
        return [""]
    if _display_width(text) <= width:
        return [text]
    plain = strip_ansi(text)
    indent = hanging_indent(plain)
    pad = " " * indent
    rows: list[str] = []
    current: list[str] = []
    used = 0
    for char in plain:
        char_width = 2 if _display_width(char) == 2 else 1
        limit = width if not rows else width - indent
        if used + char_width > limit:
            rows.append("".join(current))
            current = [pad] if pad else []
            used = len(pad)
        current.append(char)
        used += char_width
    rows.append("".join(current))
    return rows


def fit_line(text: str, width: int) -> str:
    """Fit an ANSI line to a terminal width without splitting escape codes."""
    if width <= 0:
        return ""
    plain = strip_ansi(text)
    current = 0
    end = 0
    for index, char in enumerate(plain):
        char_width = 2 if _display_width(char) == 2 else 1
        if current + char_width > width:
            break
        current += char_width
        end = index + 1
    if end == len(plain):
        return text + " " * max(0, width - current)
    return _truncate_ansi(text, width)


def _slice_display(text: str, start: int, end: int) -> str:
    """Slice plain text by terminal display columns, not Python indices."""
    if end <= start:
        return ""
    out: list[str] = []
    position = 0
    for char in text:
        width = 2 if _display_width(char) == 2 else 1
        next_position = position + width
        if position >= start and next_position <= end:
            out.append(char)
        position = next_position
        if position >= end:
            break
    return "".join(out)


def _truncate_ansi(text: str, width: int) -> str:
    out: list[str] = []
    used = 0
    index = 0
    while index < len(text):
        if text[index] == "\x1b":
            match = _ANSI_RE.match(text, index)
            if match:
                out.append(match.group(0))
                index = match.end()
                continue
        char = text[index]
        char_width = 2 if _display_width(char) == 2 else 1
        if used + char_width > max(0, width - 1):
            out.append("…")
            break
        out.append(char)
        used += char_width
        index += 1
    out.append(RESET if "\x1b[" in text else "")
    rendered = "".join(out)
    return rendered + " " * max(0, width - visible_width(rendered))


__all__ = [
    "fit_line",
    "hanging_indent",
    "strip_ansi",
    "visible_width",
    "wrap_line",
]
