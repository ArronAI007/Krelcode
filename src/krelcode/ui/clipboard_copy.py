"""Fullscreen selection extraction and asynchronous clipboard writes."""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import subprocess
import sys
import threading
from typing import Callable, Optional

from .prompt_writer import _display_width
from .tui.selection import SelectionController
from .tui.text import _slice_display, strip_ansi


class SelectionClipboardMixin:
    """Copy the current selection without blocking terminal input."""

    selection: SelectionController
    _active: bool
    _clipboard: Callable[[str], bool]
    _terminal_write: Callable[[str], None]
    _clipboard_thread: Optional[threading.Thread]
    _clipboard_generation: int
    _clipboard_lock: threading.Lock
    _clipboard_write_lock: threading.Lock
    _clipboard_loop: Optional[asyncio.AbstractEventLoop]

    def _render_content(
        self, columns: int = 0,
    ) -> tuple[list[str], dict[int, tuple[str, str]]]:
        raise NotImplementedError

    def notice(self, text: str) -> None:
        raise NotImplementedError

    def _clipboard_init(self) -> None:
        self._clipboard_thread = None
        self._clipboard_generation = 0
        self._clipboard_lock = threading.Lock()
        self._clipboard_write_lock = threading.Lock()
        self._clipboard_loop = None

    def _clipboard_bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._clipboard_loop = loop

    @staticmethod
    def _system_clipboard(text: str) -> bool:
        commands: list[list[str]]
        if sys.platform == "darwin":
            commands = [["pbcopy"]]
        elif os.name == "nt":
            commands = [["clip"]]
        else:
            commands = [
                ["wl-copy"],
                ["xclip", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--input"],
            ]
        for command in commands:
            if shutil.which(command[0]) is None:
                continue
            try:
                completed = subprocess.run(
                    command,
                    input=text.encode("utf-8"),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                )
                if completed.returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                continue
        return False

    def copy_selection(self) -> bool:
        points = self.selection.ordered()
        if points is None or points[0] == points[1]:
            return False
        self._copy_selection()
        return True

    def _copy_selection(self) -> None:
        points = self.selection.ordered()
        if points is None:
            return
        start, end = points
        if start.row == end.row and start.column == end.column:
            return
        columns, _rows = shutil.get_terminal_size((80, 24))
        content, _clicks = self._render_content(max(1, columns))
        selected: list[str] = []
        for row in range(start.row, end.row + 1):
            line = strip_ansi(content[row]) if row < len(content) else ""
            lo = start.column if row == start.row else 0
            hi = (
                end.column + 1
                if row == end.row else _display_width(line)
            )
            selected.append(_slice_display(line, lo, hi).rstrip())
        text = "\n".join(selected).rstrip("\n")
        if not text:
            return
        lines = text.count("\n") + 1
        self.notice(f"复制中… {lines} 行 · {len(text)} 字符")
        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        self._terminal_write(f"\x1b]52;c;{encoded}\x07")
        with self._clipboard_lock:
            self._clipboard_generation += 1
            generation = self._clipboard_generation
            thread = threading.Thread(
                target=self._write_clipboard,
                args=(generation, text, lines),
                name="krelcode-clipboard",
                daemon=True,
            )
            self._clipboard_thread = thread
        thread.start()

    def _write_clipboard(
        self, generation: int, text: str, lines: int,
    ) -> None:
        with self._clipboard_write_lock:
            try:
                copied = self._clipboard(text)
                error = ""
            except Exception as exc:
                copied = False
                error = type(exc).__name__
        callback = self._apply_clipboard_result
        loop = self._clipboard_loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(
                callback, generation, lines, len(text), copied, error)
        else:
            callback(generation, lines, len(text), copied, error)

    def _apply_clipboard_result(
        self,
        generation: int,
        lines: int,
        characters: int,
        copied: bool,
        error: str,
    ) -> None:
        with self._clipboard_lock:
            if generation != self._clipboard_generation:
                return
            self._clipboard_thread = None
        if not self._active:
            return
        source = "剪贴板" if copied else "OSC 52"
        suffix = "（系统剪贴板不可用）" if error else ""
        self.notice(
            f"已复制 {lines} 行 · {characters} 字符（{source}）{suffix}")

    def flush_clipboard(self, timeout: float = 1.0) -> bool:
        """Wait briefly for an injected or real clipboard write to finish."""
        with self._clipboard_lock:
            thread = self._clipboard_thread
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(timeout)
        return not thread.is_alive()


__all__ = ["SelectionClipboardMixin"]
