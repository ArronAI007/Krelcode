"""Stateful editor actions shared by the terminal line editor.

The TUI editor needs undo/redo, a kill ring, and pi-style markers for large
pastes.  Keeping that state here leaves ``TerminalLineEditor`` responsible for
terminal bytes and redraws only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..editor import EditBuffer
from .editor_layout import (
    cursor_index_for_visual,
    display_width,
    layout_text,
)
from .graphemes import graphemes
from .mouse import MouseEvent


PASTE_LINES = 10
PASTE_CHARS = 1000
_PASTE_RE = re.compile(r"\[paste #(\d+)( \+\d+ lines| \d+ chars)?\]")


@dataclass(frozen=True)
class EditSnapshot:
    text: str
    cursor: int
    pastes: tuple[tuple[int, str], ...]
    paste_counter: int


class KillRing:
    """A small Emacs-style kill ring; repeated kills accumulate."""

    def __init__(self) -> None:
        self._ring: list[str] = []

    def __len__(self) -> int:
        return len(self._ring)

    def push(self, text: str, *, prepend: bool = False, accumulate: bool = False) -> None:
        if not text:
            return
        if accumulate and self._ring:
            previous = self._ring.pop()
            text = text + previous if prepend else previous + text
        self._ring.append(text)

    def peek(self) -> str | None:
        return self._ring[-1] if self._ring else None

    def rotate(self) -> None:
        if len(self._ring) > 1:
            self._ring.insert(0, self._ring.pop())


class PasteStore:
    """Store large pastes as expandable markers, matching pi's Editor."""

    def __init__(self) -> None:
        self._items: dict[int, str] = {}
        self._counter = 0

    def marker(self, text: str) -> str | None:
        lines = text.count("\n") + 1
        if lines <= PASTE_LINES and len(text) <= PASTE_CHARS:
            return None
        self._counter += 1
        self._items[self._counter] = text
        suffix = (
            f"+{lines} lines" if lines > PASTE_LINES
            else f"{len(text)} chars"
        )
        return f"[paste #{self._counter} {suffix}]"

    def is_marker(self, text: str) -> bool:
        return bool(_PASTE_RE.fullmatch(text))

    def marker_before(self, text: str, cursor: int) -> tuple[int, int, int] | None:
        for match in _PASTE_RE.finditer(text, 0, cursor):
            if match.end() == cursor:
                return int(match.group(1)), match.start(), match.end()
        return None

    def marker_at(self, text: str, cursor: int) -> tuple[int, int, int] | None:
        match = _PASTE_RE.match(text, cursor)
        if match is None:
            return None
        return int(match.group(1)), match.start(), match.end()

    def remove(self, marker_id: int) -> None:
        self._items.pop(marker_id, None)

    def expand(self, text: str) -> str:
        def replace(match: re.Match[str]) -> str:
            return self._items.get(int(match.group(1)), match.group(0))
        return _PASTE_RE.sub(replace, text)

    @property
    def counter(self) -> int:
        return self._counter

    def snapshot(self) -> tuple[tuple[int, str], ...]:
        return tuple(sorted(self._items.items()))

    def restore(self, items: tuple[tuple[int, str], ...], counter: int) -> None:
        self._items = dict(items)
        self._counter = counter


class EditSession:
    """Editor text plus undo, kill/yank and large-paste bookkeeping."""

    def __init__(self) -> None:
        self.buffer = EditBuffer()
        self.kill_ring = KillRing()
        self.pastes = PasteStore()
        self._undo: list[EditSnapshot] = []
        self._redo: list[EditSnapshot] = []
        self._last_action = ""
        self._yank_start = 0
        self._yank_length = 0
        self._input_indent = 0

    def _snapshot(self) -> EditSnapshot:
        return EditSnapshot(
            self.buffer.text,
            self.buffer.cursor,
            self.pastes.snapshot(),
            self.pastes.counter,
        )

    def _record(self) -> None:
        self._undo.append(self._snapshot())
        if len(self._undo) > 500:
            self._undo.pop(0)
        self._redo.clear()

    def _restore(self, snapshot: EditSnapshot) -> None:
        self.buffer.set_text(snapshot.text, snapshot.cursor)
        self.pastes.restore(snapshot.pastes, snapshot.paste_counter)
        self._last_action = ""

    def undo(self) -> bool:
        if not self._undo:
            return False
        current = self._snapshot()
        target = self._undo.pop()
        self._redo.append(current)
        self._restore(target)
        return True

    def redo(self) -> bool:
        if not self._redo:
            return False
        current = self._snapshot()
        target = self._redo.pop()
        self._undo.append(current)
        self._restore(target)
        return True

    def insert(self, text: str) -> None:
        if not text:
            return
        # pi coalesces a typed word into one undo entry; whitespace (or a
        # different action) starts a new entry.
        if text.isspace() or self._last_action != "type-word":
            self._record()
        self.buffer.insert(text)
        self._last_action = "type-word"

    def paste(self, text: str) -> None:
        if not text:
            return
        self._record()
        marker = self.pastes.marker(text)
        self.buffer.insert(marker or text)
        self._last_action = ""

    def backspace(self) -> bool:
        buffer = self.buffer
        marker = self.pastes.marker_before(buffer.text, buffer.cursor)
        if marker is not None:
            marker_id, start, end = marker
            self._record()
            buffer.delete_range(start, end)
            self.pastes.remove(marker_id)
            self._last_action = ""
            return True
        if buffer.cursor <= 0:
            return False
        self._record()
        buffer.backspace()
        self._last_action = ""
        return True

    def delete(self) -> bool:
        buffer = self.buffer
        marker = self.pastes.marker_at(buffer.text, buffer.cursor)
        if marker is not None:
            marker_id, start, end = marker
            self._record()
            buffer.delete_range(start, end)
            self.pastes.remove(marker_id)
            self._last_action = ""
            return True
        if buffer.cursor >= len(buffer.text):
            return False
        self._record()
        buffer.delete()
        self._last_action = ""
        return True

    def move_left(self) -> bool:
        self._last_action = ""
        before = self.pastes.marker_before(self.buffer.text, self.buffer.cursor)
        if before is not None:
            self.buffer.cursor = before[1]
            return True
        return self.buffer.move_left()

    def move_right(self) -> bool:
        self._last_action = ""
        marker = self.pastes.marker_at(self.buffer.text, self.buffer.cursor)
        if marker is not None:
            self.buffer.cursor = marker[2]
            return True
        return self.buffer.move_right()

    def kill_to_start(self) -> bool:
        buffer = self.buffer
        line_start = buffer.text.rfind("\n", 0, buffer.cursor) + 1
        if buffer.cursor > line_start:
            start = line_start
        elif buffer.cursor > 0:
            start = buffer.cursor - 1
        else:
            return False
        self._record()
        removed = buffer.delete_range(start, buffer.cursor)
        self.kill_ring.push(removed, prepend=True, accumulate=self._last_action == "kill")
        self._last_action = "kill"
        return True

    def kill_to_end(self) -> bool:
        buffer = self.buffer
        line_end = buffer.text.find("\n", buffer.cursor)
        if buffer.cursor < len(buffer.text) and line_end != buffer.cursor:
            end = line_end if line_end >= 0 else len(buffer.text)
        elif line_end >= 0:
            end = line_end + 1
        else:
            return False
        self._record()
        removed = buffer.delete_range(buffer.cursor, end)
        self.kill_ring.push(removed, accumulate=self._last_action == "kill")
        self._last_action = "kill"
        return True

    def kill_word_before(self) -> bool:
        buffer = self.buffer
        original = buffer.cursor
        if not buffer.move_word_left():
            return False
        start = buffer.cursor
        self._record()
        removed = buffer.delete_range(start, original)
        self.kill_ring.push(removed, prepend=True, accumulate=self._last_action == "kill")
        self._last_action = "kill"
        return True

    def kill_word_after(self) -> bool:
        buffer = self.buffer
        original = buffer.cursor
        if not buffer.move_word_right():
            return False
        end = buffer.cursor
        buffer.cursor = original
        self._record()
        removed = buffer.delete_range(original, end)
        self.kill_ring.push(removed, accumulate=self._last_action == "kill")
        self._last_action = "kill"
        return True

    def yank(self) -> bool:
        text = self.kill_ring.peek()
        if text is None:
            return False
        self._record()
        start = self.buffer.cursor
        self.buffer.insert(text)
        self._yank_start = start
        self._yank_length = len(text)
        self._last_action = "yank"
        return True

    def yank_pop(self) -> bool:
        if self._last_action != "yank" or len(self.kill_ring) <= 1:
            return False
        self._record()
        self.buffer.delete_range(
            self._yank_start, self._yank_start + self._yank_length)
        self.kill_ring.rotate()
        text = self.kill_ring.peek() or ""
        self.buffer.insert(text)
        self._yank_length = len(text)
        self._last_action = "yank"
        return True

    def expanded_text(self) -> str:
        return self.pastes.expand(self.buffer.text)

    def set_text(self, text: str, cursor: int | None = None) -> None:
        if text == self.buffer.text and cursor in (None, self.buffer.cursor):
            return
        self._record()
        self.pastes.restore((), 0)
        self.buffer.set_text(text, cursor)
        self._last_action = ""

    def page_scroll(self, direction: int, width: int, rows: int) -> bool:
        """Move the cursor by one editor page, keeping its visual column."""
        self._last_action = ""
        indent = max(0, self._input_indent)
        layout = layout_text(
            self.buffer.text,
            self.buffer.cursor_line_column()[0],
            display_width(
                self.buffer.text[
                    self.buffer.text.rfind("\n", 0, self.buffer.cursor) + 1:
                    self.buffer.cursor
                ]
            ),
            width=max(1, width),
            continuation_indent=indent,
            initial_indent=indent,
        )
        page = max(5, rows * 3 // 10)
        target = max(
            0, min(len(layout.rows) - 1, layout.cursor_row + direction * page))
        return self.set_cursor_visual(target, layout.cursor_column, width)

    def move_visual(self, direction: int, width: int) -> bool:
        """Move one wrapped visual row, preserving the display column."""
        cursor_line, cursor_column = self.buffer.cursor_line_column()
        indent = max(0, self._input_indent)
        layout = layout_text(
            self.buffer.text,
            cursor_line,
            cursor_column,
            width=max(1, width),
            continuation_indent=indent,
            initial_indent=indent,
        )
        target_row = layout.cursor_row + direction
        if target_row < 0 or target_row >= len(layout.rows):
            return False
        target = cursor_index_for_visual(
            layout,
            self.buffer.text,
            target_row,
            layout.cursor_column,
        )
        if target is None:
            return False
        self.buffer.cursor = target
        self._last_action = ""
        return True

    def jump_to(self, char: str, direction: str) -> bool:
        """Move to the next/previous occurrence of ``char`` (pi Ctrl-]/Ctrl-Alt-])."""
        self._last_action = ""
        lines = self.buffer.text.split("\n")
        line, column = self.buffer.cursor_line_column()
        absolute = self.buffer.cursor - column
        if direction == "forward":
            for index in range(line, len(lines)):
                start = column + 1 if index == line else 0
                found = lines[index].find(char, start)
                if found >= 0:
                    self.buffer.cursor = absolute + found
                    return True
                absolute += len(lines[index]) + 1
        else:
            for index in range(line, -1, -1):
                start = column - 1 if index == line else len(lines[index])
                found = lines[index].rfind(char, 0, start + 1)
                if found >= 0:
                    self.buffer.cursor = (
                        sum(len(part) + 1 for part in lines[:index]) + found
                    )
                    return True
        return False

    def set_cursor_visual(self, row: int, column: int, width: int) -> bool:
        self._last_action = ""
        continuation_indent = max(0, self._input_indent)
        cursor_line, cursor_column = self.buffer.cursor_line_column()
        layout = layout_text(
            self.buffer.text,
            cursor_line,
            cursor_column,
            width=max(1, width),
            continuation_indent=continuation_indent,
            initial_indent=continuation_indent,
        )
        if row < 0 or row >= len(layout.rows):
            return False
        target_index = cursor_index_for_visual(
            layout, self.buffer.text, row, column)
        if target_index is None:
            return False
        self.buffer.cursor = target_index
        return True


__all__ = [
    "EditSession",
    "EditSnapshot",
    "KillRing",
    "PasteStore",
    "apply_session_escape",
    "click_input_cursor",
]


def click_input_cursor(
    session: EditSession,
    prompt: object,
    event: MouseEvent,
    *,
    columns: int,
) -> bool:
    """Route an input-dock click to the editor cursor, if the prompt supports it."""
    handler = getattr(prompt, "input_click", None)
    if handler is None:
        return False
    position = handler(event)
    if position is None:
        return False
    indent = int(getattr(prompt, "input_indent", 0))
    session._input_indent = indent
    return session.set_cursor_visual(
        position[0], position[1], max(1, columns - 1))


def apply_session_escape(session: EditSession, sequence: bytes) -> tuple[bool, bool]:
    """Apply one raw escape sequence; return (handled, queue_next)."""
    if sequence in (b"\r", b"\n", b"[13;3u", b"[27;3;13~"):
        return True, True
    if sequence in (b"[13;2u", b"[27;2;13~"):
        session.insert("\n")
        return True, False
    if sequence == b"[3~":
        session.delete()
        return True, False
    if sequence == b"[3;5~":
        session.kill_word_after()
        return True, False
    if sequence in (b"b", b"B", b"[1;5D", b"[1;3D", b"[5D"):
        session.buffer.move_word_left()
        return True, False
    if sequence in (b"f", b"F", b"[1;5C", b"[1;3C", b"[5C"):
        session.buffer.move_word_right()
        return True, False
    if sequence in (b"d", b"D"):
        session.kill_word_after()
        return True, False
    if sequence in (b"y", b"Y"):
        session.yank_pop()
        return True, False
    if sequence in (b"z", b"Z", b"[45;6u"):
        session.redo()
        return True, False
    if sequence == b"\x7f":
        session.kill_word_before()
        return True, False
    return False, False
