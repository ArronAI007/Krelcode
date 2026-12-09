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
    before: list[str] = []
    selected: list[str] = []
    after: list[str] = []
    position = 0
    last_sgr = ""
    index = 0
    while index < len(text):
        match = _ANSI_RE.match(text, index)
        if match:
            code = match.group(0)
            if _SGR_RE.fullmatch(code):
                last_sgr = code
            if position < start:
                before.append(code)
            elif position < end:
                selected.append(code)
            else:
                after.append(code)
            index = match.end()
            continue
        char = text[index]
        width = 2 if _display_width(char) == 2 else 1
        nxt = position + width
        if nxt <= start:
            before.append(char)
        elif position >= end:
            after.append(char)
        else:
            selected.append(char)
        position = nxt
        index += 1
    after_text = "".join(after)
    if after_text and last_sgr:
        after_text = last_sgr + after_text
    return "".join(before), "".join(selected), after_text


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
    "apply_selection_highlight",
    "fit_line",
    "hanging_indent",
    "split_ansi_columns",
    "strip_ansi",
    "visible_width",
    "wrap_line",
]
