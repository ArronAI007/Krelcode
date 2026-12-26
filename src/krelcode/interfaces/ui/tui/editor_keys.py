"""Raw escape-sequence handling for the terminal editor buffer."""

from __future__ import annotations

from typing import Optional

from krelcode.core.messages import ImageRef
from ..editor import EditBuffer
from .editor_types import ReplControl, TerminalSubmission


def apply_escape_sequence(
    sequence: bytes,
    buffer: EditBuffer | list[str],
    *,
    images: tuple[ImageRef, ...] = (),
) -> Optional[TerminalSubmission | ReplControl]:
    """Apply cursor/delete escape keys; special submit actions are returned."""
    if isinstance(buffer, list):
        state = EditBuffer("".join(buffer))
    else:
        state = buffer

    if not sequence:
        return ReplControl.INTERRUPT  # lone ESC
    if sequence == b"[Z":  # Shift-Tab
        return ReplControl.CYCLE_PERMISSION
    if sequence in (b"\r", b"\n", b"[13;3u", b"[27;3;13~"):
        return TerminalSubmission(
            state.text, queue_next=True, images=images)  # Alt+Enter
    if sequence in (b"[13;2u", b"[27;2;13~"):  # Shift+Enter
        state.insert("\n")
    elif sequence in (b"[D", b"OD"):  # Left
        state.move_left()
    elif sequence in (b"[C", b"OC"):  # Right
        state.move_right()
    elif sequence in (b"[H", b"OH", b"[1~", b"[7~"):  # Home
        state.move_home()
    elif sequence in (b"[F", b"OF", b"[4~", b"[8~"):  # End
        state.move_end()
    elif sequence == b"[3~":  # Delete
        state.delete()
    elif sequence == b"[3;5~":  # Ctrl-Delete
        state.delete_word_after()
    elif sequence in (b"b", b"B"):  # Alt-B
        state.move_word_left()
    elif sequence in (b"f", b"F"):  # Alt-F
        state.move_word_right()
    elif sequence == b"\x7f":  # Alt-Backspace
        state.delete_word_before()
    if isinstance(buffer, list):
        buffer[:] = list(state.text)
    return None


__all__ = ["apply_escape_sequence"]
