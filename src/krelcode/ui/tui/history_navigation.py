"""History and wrapped-row navigation for the terminal line editor."""

from __future__ import annotations

import os
import shutil
from typing import Protocol

from ..editor import EditBuffer, InputHistory
from .editor_session import EditSession


class HistoryNavigationHost(Protocol):
    _history: InputHistory
    _session: EditSession | None

    @property
    def _prompt(self) -> object: ...


def navigate_history(
    host: HistoryNavigationHost,
    sequence: bytes,
    buffer: EditBuffer | list[str],
    *,
    visual: bool = False,
) -> bool:
    state = EditBuffer("".join(buffer)) if isinstance(buffer, list) else buffer
    session = host._session
    if visual and isinstance(buffer, EditBuffer) and session is not None:
        session._input_indent = int(
            getattr(host._prompt, "input_indent", 0))
        width = max(1, shutil.get_terminal_size((80, 24)).columns - 1)
        if sequence in (b"[A", b"OA") and session.move_visual(-1, width):
            return True
        if sequence in (b"[B", b"OB") and session.move_visual(1, width):
            return True

    if sequence in (b"[A", b"OA"):
        if "\n" in state.text and state.move_line_up():
            if isinstance(buffer, list):
                buffer[:] = list(state.text)
            return True
        state.set_text(host._history.previous(state.text))
        if isinstance(buffer, list):
            buffer[:] = list(state.text)
        return True
    if sequence in (b"[B", b"OB"):
        if "\n" in state.text and state.move_line_down():
            if isinstance(buffer, list):
                buffer[:] = list(state.text)
            return True
        state.set_text(host._history.next(state.text))
        if isinstance(buffer, list):
            buffer[:] = list(state.text)
        return True
    return False


__all__ = ["HistoryNavigationHost", "navigate_history"]
