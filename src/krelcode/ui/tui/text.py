"""Terminal text measurement and width-aware wrapping primitives."""

from __future__ import annotations

import re

from ..render import RESET
from .graphemes import (
    display_width as _display_width,
    iter_ansi_tokens,
    slice_columns,
    strip_ansi,
    truncate_columns,
)


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_HANGING_PREFIX = re.compile(r"^([ \t]*[⏺⎿❯↳•·✻]?[ \t]?)")


def visible_width(text: str) -> int:
    return _display_width(text)


def hanging_indent(text: str) -> int:
    match = _HANGING_PREFIX.match(text)
    return min(4, _display_width(match.group(1)) if match else 0)


def wrap_line(text: str, width: int) -> list[str]:
    """Wrap one logical line without splitting graphemes or losing SGR."""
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
    active_sgr: list[str] = []

    def close_row() -> None:
        nonlocal current, used, active_sgr
        if active_sgr:
            current.append(RESET)
        rows.append("".join(current))
        current = list(active_sgr)
        if pad:
            current.append(pad)
        used = indent

    for is_ansi, token, token_width in iter_ansi_tokens(text):
        if is_ansi:
            current.append(token)
            if _SGR_RE.fullmatch(token):
                if token in {"\x1b[0m", "\x1b[m"}:
                    active_sgr = []
                else:
                    active_sgr.append(token)
            continue
        if current and used + token_width > width:
            close_row()
        current.append(token)
        used += token_width
    rows.append("".join(current))
    return rows


def fit_line(text: str, width: int) -> str:
    """Fit an ANSI line to a terminal width without splitting escape codes."""
    if width <= 0:
        return ""
    rendered = truncate_columns(text, width)
    return rendered + " " * max(0, width - visible_width(rendered))


def _slice_display(text: str, start: int, end: int) -> str:
    """Slice selected text by terminal columns, preserving whole graphemes."""
    return slice_columns(text, start, end)[1]


def apply_selection_highlight(text: str) -> str:
    """把一段文本包成反显（pi 的 ``applySelectionHighlight``）。

    关键点：文本内部每个 SGR（颜色/重置）之后都要**重新进入反显**，
    否则内联样式会把 ``\x1b[7m`` 顶掉，选区看起来断断续续。
    """
    if not text:
        return text
    out: list[str] = ["\x1b[7m"]
    index = 0
    while index < len(text):
        match = _ANSI_RE.match(text, index)
        if match:
            code = match.group(0)
            out.append(code)
            if code.endswith("m"):
                out.append("\x1b[7m")
            index = match.end()
            continue
        out.append(text[index])
        index += 1
    out.append("\x1b[27m")
    return "".join(out)


def split_ansi_columns(
    text: str, start: int, end: int,
) -> tuple[str, str, str]:
    """按显示列把带 ANSI 的行切成 (before, selected, after)，保留颜色。

    边界向外吸附：宽字符（CJK/emoji）永远不会被切成半个。
    ``after`` 会重放进入选区前最后一个 SGR，避免尾部颜色丢状态。
    """
    return slice_columns(text, start, end)


def _truncate_ansi(text: str, width: int) -> str:
    return truncate_columns(text, width)


__all__ = [
    "apply_selection_highlight",
    "fit_line",
    "hanging_indent",
    "split_ansi_columns",
    "strip_ansi",
    "visible_width",
    "wrap_line",
]
