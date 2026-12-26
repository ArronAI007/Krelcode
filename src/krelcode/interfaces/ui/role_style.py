"""Role background bands for the CLI transcript.

User input, agent thinking and final answer each get their own muted
background + foreground pair so they stay distinguishable on both light and
dark terminals.  Slash completion rows intentionally opt out of backgrounds.
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Collection, Mapping, Sequence
from typing import Callable, Optional

from .tui.graphemes import display_width, strip_ansi

RESET = "\x1b[0m"
ROLE_USER = "user"
ROLE_THINKING = "thinking"
ROLE_ANSWER = "answer"
ROLE_TOOL = "tool"

ROLE_STYLES: dict[str, tuple[str, str]] = {
    # 浅蓝底 + 深色字：浅色/深色终端都保持可读
    ROLE_USER: ("\x1b[48;5;153m", "\x1b[38;5;235m"),
    # 浅紫灰底 + 柔和深灰字
    ROLE_THINKING: ("\x1b[48;5;189m", "\x1b[38;5;239m"),
    # 浅灰底 + 深色字
    ROLE_ANSWER: ("\x1b[48;5;254m", "\x1b[38;5;235m"),
    # 工具调用/输出：pi 风格的浅灰底块
    ROLE_TOOL: ("\x1b[48;5;253m", "\x1b[38;5;235m"),
}

_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
_REWRITE = "\r\x1b[2K"


def _clears_role(params: str) -> bool:
    if params == "":
        return True
    return any(
        part in {"0", "39", "49"} for part in params.split(";")
    )


def _reapply(text: str, prefix: str) -> str:
    """Re-enter the role style after inline resets such as ``\\x1b[0m``."""
    return _SGR_RE.sub(
        lambda match: match.group(0) + (
            prefix if _clears_role(match.group(1)) else ""
        ),
        text,
    )


def role_prefix(role: str) -> str:
    style = ROLE_STYLES.get(role)
    return style[0] + style[1] if style else ""


def paint_role_line(
    text: str,
    role: str,
    *,
    color: bool,
    width: Optional[int] = None,
) -> str:
    """Wrap one transcript row in its role background and optional padding."""
    prefix = role_prefix(role) if color else ""
    if not prefix:
        return text
    styled = prefix + _reapply(text, prefix)
    if width is not None and width > 0:
        padding = max(0, width - display_width(strip_ansi(text)))
        if padding:
            styled += " " * padding
    return styled + RESET


def _terminal_width() -> int:
    columns = shutil.get_terminal_size((80, 24)).columns
    return max(1, columns - 1)


def _append_thinking(kept: list[str], content: str) -> None:
    body = strip_ansi(content or "").strip("\n")
    if not body.strip():
        return
    if kept and kept[-1].strip():
        kept.append("")
    kept.append("✻ Thinking")
    for line in body.splitlines():
        kept.append(f"  {line}" if line.strip() else "")
    kept.append("")


def format_exit_transcript(
    transcript: Sequence[str],
    *,
    header_rows: Collection[int],
    thinking_rows: Mapping[int, object],
    row_roles: Mapping[int, str],
) -> str:
    """Build the post-exit dump: keep answers and static thinking content."""
    kept: list[str] = []
    for index, line in enumerate(transcript):
        if index in header_rows:
            continue
        block = thinking_rows.get(index)
        if block is not None or row_roles.get(index) == ROLE_THINKING:
            if block is not None:
                _append_thinking(
                    kept, str(getattr(block, "content", "") or ""))
            continue
        plain = strip_ansi(line)
        if not plain.strip() and (not kept or not kept[-1].strip()):
            continue
        kept.append(plain)
    return "\n".join(kept).rstrip()


def cap_exit_transcript(
    text: str,
    *,
    max_lines: int,
    head_lines: int = 60,
) -> str:
    """Cap a very long exit transcript while keeping the question/thinking head."""
    if max_lines <= 0:
        return text
    lines = text.split("\n")
    if len(lines) <= max_lines:
        return text
    head_count = min(max(1, head_lines), max(1, max_lines // 4))
    tail_count = max(0, max_lines - head_count - 1)
    omitted = len(lines) - head_count - tail_count
    kept = list(lines[:head_count])
    kept.append(f"…（中间省略 {omitted} 行）…")
    if tail_count:
        kept.extend(lines[len(lines) - tail_count:])
    return "\n".join(kept)


def has_visible_content(text: str) -> bool:
    return bool(strip_ansi(text).strip())


class BlockGapTracker:
    """Insert one blank line when the transcript moves to a different block."""

    def __init__(self) -> None:
        self._last_role = ""
        self._pending = False

    def set_role(self, role: str) -> None:
        role = str(role or "")
        if not role:
            return
        if self._last_role and role != self._last_role:
            self._pending = True
        self._last_role = role

    def consume(self) -> bool:
        if not self._pending:
            return False
        self._pending = False
        return True


class RoleLineWriter:
    """Stream writer that paints native-mode lines with the active role bg."""

    def __init__(
        self,
        write: Callable[[str], None],
        *,
        color: bool,
        width: Optional[Callable[[], int]] = None,
    ) -> None:
        self._write = write
        self._color = bool(color)
        self._width = width or _terminal_width
        self._role = ""
        self._styled = False
        self._column = 0
        self._at_line_start = True
        self._gaps = BlockGapTracker()

    def set_role(self, role: str) -> None:
        role = str(role or "")
        if role == self._role:
            return
        if self._styled and self._column > 0:
            self._finish_line()
        elif self._styled:
            self._write(RESET)
            self._styled = False
            self._column = 0
        self._role = role
        self._gaps.set_role(role)

    def _raw(self, text: str) -> None:
        if not text:
            return
        self._write(text)
        self._at_line_start = text.endswith("\n")

    def write(self, text: str) -> None:
        if not text:
            return
        if (self._role and has_visible_content(text)
                and self._gaps.consume()):
            self._raw("\n" if self._at_line_start else "\n\n")
        prefix = role_prefix(self._role) if self._color else ""
        if not prefix:
            self._raw(text)
            return
        out: list[str] = []
        segments = text.split("\n")
        for index, segment in enumerate(segments):
            if segment:
                self._emit_segment(segment, prefix, out)
            if index < len(segments) - 1:
                self._emit_newline(prefix, out)
        if out:
            self._raw("".join(out))

    def _emit_segment(
        self, segment: str, prefix: str, out: list[str],
    ) -> None:
        parts = segment.split(_REWRITE)
        for part_index, part in enumerate(parts):
            if part_index:
                out.append(_REWRITE)
                self._column = 0
                out.append(prefix)
                self._styled = True
            if not self._styled:
                out.append(prefix)
                self._styled = True
            if part:
                out.append(_reapply(part, prefix))
                width = max(1, self._width())
                self._column = (
                    self._column + display_width(strip_ansi(part))
                ) % width

    def _emit_newline(self, prefix: str, out: list[str]) -> None:
        if not self._styled:
            out.append(prefix)
            self._styled = True
        width = max(1, self._width())
        padding = max(0, width - self._column)
        if padding:
            out.append(" " * padding)
        out.append(RESET + "\n")
        self._styled = False
        self._column = 0

    def _finish_line(self) -> None:
        prefix = role_prefix(self._role)
        out: list[str] = []
        if not self._styled:
            out.append(prefix)
            self._styled = True
        width = max(1, self._width())
        padding = max(0, width - self._column)
        if padding:
            out.append(" " * padding)
        out.append(RESET + "\n")
        self._raw("".join(out))
        self._styled = False
        self._column = 0


__all__ = [
    "RESET",
    "ROLE_ANSWER",
    "ROLE_STYLES",
    "ROLE_THINKING",
    "ROLE_USER",
    "BlockGapTracker",
    "cap_exit_transcript",
    "RoleLineWriter",
    "format_exit_transcript",
    "has_visible_content",
    "paint_role_line",
    "role_prefix",
]
