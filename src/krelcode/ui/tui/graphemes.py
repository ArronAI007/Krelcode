"""Zero-dependency grapheme segmentation and ANSI-aware column operations."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from functools import lru_cache

_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*?(?:\x07|\x1b\\)"
    r"|_[^\x07]*?(?:\x07|\x1b\\)|G[^\x1b]*\x1b\\)"
)
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_RESET_SGR_RE = re.compile(r"\x1b\[(?:0|)m")

_ZWJ = "\u200d"
_ZWNJ = "\u200c"
_VS16 = "\ufe0f"


def _is_control(char: str) -> bool:
    value = ord(char)
    return value < 0x20 or 0x7F <= value <= 0x9F


def _is_extend(char: str) -> bool:
    value = ord(char)
    return (
        unicodedata.category(char) in {"Mn", "Me"}
        or char == _ZWNJ
        or 0xFE00 <= value <= 0xFE0F
        or 0xE0100 <= value <= 0xE01EF
        or 0x1F3FB <= value <= 0x1F3FF
        or 0xE0020 <= value <= 0xE007F
    )


def _is_spacing_mark(char: str) -> bool:
    return unicodedata.category(char) == "Mc"


def _is_prepend(char: str) -> bool:
    value = ord(char)
    return (
        0x0600 <= value <= 0x0605
        or value == 0x06DD
        or value == 0x070F
        or 0x0890 <= value <= 0x0891
        or value == 0x08E2
        or value == 0x110BD
    )


def _is_regional_indicator(char: str) -> bool:
    return 0x1F1E6 <= ord(char) <= 0x1F1FF


def _is_pictographic(char: str) -> bool:
    value = ord(char)
    return (
        0x1F000 <= value <= 0x1FAFF
        or 0x2600 <= value <= 0x27BF
        or 0x2300 <= value <= 0x23FF
        or 0x2B00 <= value <= 0x2BFF
        or 0x1FC00 <= value <= 0x1FFFD
    )


def _hangul_kind(char: str) -> str:
    value = ord(char)
    if 0x1100 <= value <= 0x115F or 0xA960 <= value <= 0xA97C:
        return "L"
    if 0x1160 <= value <= 0x11A7 or 0xD7B0 <= value <= 0xD7C6:
        return "V"
    if 0x11A8 <= value <= 0x11FF or 0xD7CB <= value <= 0xD7FB:
        return "T"
    if 0xAC00 <= value <= 0xD7A3:
        return "LV" if (value - 0xAC00) % 28 == 0 else "LVT"
    return ""


def _hangul_join(previous: str, current: str) -> bool:
    left = _hangul_kind(previous)
    right = _hangul_kind(current)
    return (
        (left == "L" and right in {"L", "V", "LV", "LVT"})
        or (left in {"LV", "V"} and right in {"V", "T"})
        or (left in {"LVT", "T"} and right == "T")
    )


def graphemes(text: str) -> list[str]:
    """Split plain text into extended grapheme clusters."""
    if not text:
        return []
    clusters = [text[0]]
    regional_count = 1 if _is_regional_indicator(text[0]) else 0
    for char in text[1:]:
        cluster = clusters[-1]
        previous = cluster[-1]
        join = False
        if previous == "\r" and char == "\n":
            join = True
        elif not (_is_control(previous) or _is_control(char)):
            if _is_prepend(previous):
                join = True
            elif _is_extend(char) or _is_spacing_mark(char) or char == _ZWJ:
                join = True
            elif _hangul_join(previous, char):
                join = True
            elif _is_regional_indicator(previous) and _is_regional_indicator(char):
                join = regional_count % 2 == 1
            elif previous == _ZWJ and _is_pictographic(char):
                join = True
        if join:
            clusters[-1] += char
        else:
            clusters.append(char)
        if _is_regional_indicator(char):
            regional_count = regional_count + 1 if join else 1
        else:
            regional_count = 0
    return clusters


@lru_cache(maxsize=8192)
def grapheme_width(cluster: str) -> int:
    """Terminal cell width for one grapheme cluster."""
    if not cluster or cluster in {"\n", "\r"}:
        return 0
    codepoints = [char for char in cluster if not _is_control(char)]
    if not codepoints:
        return 0
    if (
        any(_is_regional_indicator(char) for char in codepoints)
        or _ZWJ in cluster
        or _VS16 in cluster
        or any(0x1F3FB <= ord(char) <= 0x1F3FF for char in codepoints)
    ):
        return 2
    base = next(
        (
            char for char in codepoints
            if not _is_extend(char) and not _is_spacing_mark(char)
        ),
        codepoints[0],
    )
    if unicodedata.combining(base) or base == _ZWNJ:
        return 0
    return 2 if unicodedata.east_asian_width(base) in {"W", "F"} else 1


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def iter_ansi_tokens(text: str) -> Iterator[tuple[bool, str, int]]:
    """Yield ``(is_ansi, token, width)`` while preserving control sequences."""
    index = 0
    while index < len(text):
        if text[index] == "\x1b":
            match = _ANSI_RE.match(text, index)
            if match is not None:
                yield True, match.group(0), 0
                index = match.end()
                continue
            # Never let an unterminated escape sequence stall tokenization.
            yield True, text[index], 0
            index += 1
            continue
        next_escape = text.find("\x1b", index)
        end = len(text) if next_escape < 0 else next_escape
        for cluster in graphemes(text[index:end]):
            yield False, cluster, grapheme_width(cluster)
        index = end


@lru_cache(maxsize=32768)
def display_width(text: str) -> int:
    return sum(width for _ansi, _token, width in iter_ansi_tokens(text))


def truncate_columns(text: str, width: int, *, ellipsis: str = "…") -> str:
    """Truncate ANSI text without splitting a grapheme cluster."""
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    budget = max(0, width - grapheme_width(ellipsis))
    out: list[str] = []
    used = 0
    for is_ansi, token, token_width in iter_ansi_tokens(text):
        if is_ansi:
            out.append(token)
            continue
        if used + token_width > budget:
            break
        out.append(token)
        used += token_width
    if ellipsis:
        out.append(ellipsis)
    rendered = "".join(out)
    if any(_SGR_RE.fullmatch(token) for ansi, token, _ in iter_ansi_tokens(text) if ansi):
        rendered += "\x1b[0m"
    return rendered


def wrap_columns(text: str, width: int) -> list[str]:
    """Hard-wrap ANSI text by columns without splitting grapheme clusters."""
    if width <= 0:
        return [""]
    if not text:
        return [""]
    rows: list[str] = []
    current: list[str] = []
    active_sgr: list[str] = []
    used = 0

    def close_row() -> None:
        nonlocal current, used
        if active_sgr:
            current.append("\x1b[0m")
        rows.append("".join(current))
        current = list(active_sgr)
        used = 0

    for is_ansi, token, token_width in iter_ansi_tokens(text):
        if is_ansi:
            current.append(token)
            if _SGR_RE.fullmatch(token):
                if _RESET_SGR_RE.fullmatch(token):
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


def slice_columns(
    text: str, start: int, end: int,
) -> tuple[str, str, str]:
    """Split ANSI text into before/selected/after display-column ranges."""
    if end <= start:
        return text, "", ""
    before: list[str] = []
    selected: list[str] = []
    after: list[str] = []
    position = 0
    active_sgr: list[str] = []
    selected_started = False
    for is_ansi, token, token_width in iter_ansi_tokens(text):
        if is_ansi:
            if _SGR_RE.fullmatch(token):
                if _RESET_SGR_RE.fullmatch(token):
                    active_sgr = []
                else:
                    active_sgr.append(token)
            if position < start:
                before.append(token)
            elif position < end:
                selected.append(token)
                selected_started = True
            else:
                after.append(token)
            continue
        next_position = position + token_width
        if next_position <= start:
            before.append(token)
        elif position >= end:
            after.append(token)
        else:
            if not selected_started and start > 0 and active_sgr:
                selected.extend(active_sgr)
            selected_started = True
            selected.append(token)
        position = next_position
    after_text = "".join(after)
    if after_text and active_sgr:
        after_text = "".join(active_sgr) + after_text
    return "".join(before), "".join(selected), after_text


def clip_columns(text: str, start: int, width: int) -> str:
    """Return visible ANSI text for a horizontal viewport slice."""
    if width <= 0:
        return ""
    before, selected, after = slice_columns(
        text, max(0, start), max(0, start) + width)
    if start <= 0:
        return selected
    if display_width(before) < start:
        selected = " " * (start - display_width(before)) + selected
    return selected


def render_cursor(text: str, column: int) -> str:
    """Render a reverse-video cursor cell at a display-column position."""
    position = 0
    rendered: list[str] = []
    inserted = False
    for is_ansi, token, token_width in iter_ansi_tokens(text):
        if is_ansi:
            rendered.append(token)
            continue
        if not inserted and position <= column < position + token_width:
            rendered.extend(("\x1b[7m", token, "\x1b[27m"))
            inserted = True
        else:
            rendered.append(token)
        position += token_width
    if not inserted:
        rendered.extend(("\x1b[7m", " ", "\x1b[27m"))
    return "".join(rendered)


__all__ = [
    "display_width",
    "clip_columns",
    "grapheme_width",
    "graphemes",
    "iter_ansi_tokens",
    "render_cursor",
    "slice_columns",
    "strip_ansi",
    "truncate_columns",
    "wrap_columns",
]
