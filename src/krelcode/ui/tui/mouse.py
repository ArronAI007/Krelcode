"""SGR mouse and cursor-position escape sequence helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# 鼠标上报模式的唯一来源（全屏页与行编辑器都必须用同一组）：
#   1000 = 点击（按下/抬起）
#   1002 = 按键拖动（**拖选必需**：只开 1000 时终端永不上报拖动，
#          选区建立不起来 → 应用内复制静默失效，且终端原生选择已被接管）
#   1006 = SGR 坐标编码（支持超过 223 列）
MOUSE_ENABLE = "\x1b[?1000h\x1b[?1002h\x1b[?1006h"
MOUSE_DISABLE = "\x1b[?1006l\x1b[?1002l\x1b[?1000l"
CURSOR_POSITION_QUERY = "\x1b[6n"

_SGR_MOUSE_RE = re.compile(r"^\[<(\d+);(\d+);(\d+)([Mm])$")
_CURSOR_POSITION_RE = re.compile(r"^\[(\d+);(\d+)R$")


@dataclass(frozen=True)
class MouseEvent:
    """A decoded SGR mouse event using 1-based terminal coordinates."""

    button: int
    x: int
    y: int
    pressed: bool
    modifiers: frozenset[str] = frozenset()

    @property
    def is_left_click(self) -> bool:
        return self.pressed and (self.button & 0b11) == 0


def parse_sgr_mouse(sequence: bytes | str) -> Optional[MouseEvent]:
    """Decode ``ESC[<button;x;yM/m``.

    The leading ESC may be present.  The mouse button field follows xterm's
    SGR encoding; modifier bits are retained for future bindings.
    """
    if isinstance(sequence, bytes):
        try:
            text = sequence.decode("ascii")
        except UnicodeDecodeError:
            return None
    else:
        text = sequence
    if text.startswith("\x1b"):
        text = text[1:]
    match = _SGR_MOUSE_RE.fullmatch(text)
    if match is None:
        return None
    button = int(match.group(1))
    x = int(match.group(2))
    y = int(match.group(3))
    if x <= 0 or y <= 0:
        return None
    modifiers: set[str] = set()
    if button & 4:
        modifiers.add("shift")
    if button & 8:
        modifiers.add("alt")
    if button & 16:
        modifiers.add("ctrl")
    return MouseEvent(
        button=button,
        x=x,
        y=y,
        pressed=match.group(4) == "M",
        modifiers=frozenset(modifiers),
    )


def parse_x10_mouse(sequence: bytes | str) -> Optional[MouseEvent]:
    """Decode the legacy ``ESC[M Cb Cx Cy`` mouse report.

    Apple Terminal supports button tracking but does not honor SGR (1006) in
    every macOS release; it falls back to the three-byte X10 encoding.  Without
    this decoder a drag looks like ordinary keyboard escape input and fullscreen
    selection silently does nothing.
    """
    if isinstance(sequence, bytes):
        # X10 payload bytes are not UTF-8; latin-1 preserves them one-to-one.
        text = sequence.decode("latin-1")
    else:
        text = sequence
    if text.startswith("\x1b"):
        text = text[1:]
    if len(text) != 5 or not text.startswith("[M"):
        return None
    raw_button = ord(text[2]) - 32
    x = ord(text[3]) - 32
    y = ord(text[4]) - 32
    if x <= 0 or y <= 0 or raw_button < 0:
        return None
    modifiers: set[str] = set()
    if raw_button & 4:
        modifiers.add("shift")
    if raw_button & 8:
        modifiers.add("alt")
    if raw_button & 16:
        modifiers.add("ctrl")
    # X10 has no SGR "m" release marker: button 3 means release.  Keep the
    # motion bit so a drag remains a drag, but clear the button bits.
    pressed = (raw_button & 3) != 3
    button = raw_button if pressed else raw_button & ~3
    return MouseEvent(
        button=button,
        x=x,
        y=y,
        pressed=pressed,
        modifiers=frozenset(modifiers),
    )


def parse_cursor_position(sequence: bytes | str) -> Optional[tuple[int, int]]:
    """Decode a CPR/DSR response ``ESC[row;columnR`` as 1-based values."""
    if isinstance(sequence, bytes):
        try:
            text = sequence.decode("ascii")
        except UnicodeDecodeError:
            return None
    else:
        text = sequence
    if text.startswith("\x1b"):
        text = text[1:]
    match = _CURSOR_POSITION_RE.fullmatch(text)
    if match is None:
        return None
    row, column = int(match.group(1)), int(match.group(2))
    if row <= 0 or column <= 0:
        return None
    return row, column
