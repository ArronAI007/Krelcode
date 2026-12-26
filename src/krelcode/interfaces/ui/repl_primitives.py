"""Low-level terminal input primitives shared by REPL adapters.

This module deliberately has no dependency on ``ui.repl``, the conversation
host, or the terminal presenter.  It owns prompt drawing, the raw terminal line
editor, and display-width helpers so higher-level adapters can compose them
without an import cycle.
"""

from __future__ import annotations

import codecs
import os
import re
import select
import shutil
import sys
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Callable, Optional

termios: Optional[ModuleType]
tty: Optional[ModuleType]
try:  # POSIX TTY；Windows 自动退回普通 input()
    import termios as _termios
    import tty as _tty
except ImportError:  # pragma: no cover - Windows
    termios = None
    tty = None
else:
    termios = _termios
    tty = _tty

from . import terminal_restore
from .diff_review import DiffPager
from .clipboard import read_clipboard_image
from krelcode.core.messages import ImageRef
from krelcode.state.session.attachments import MAX_IMAGES
from .editor import (
    EditBuffer,
    HistorySearch,
    InputHistory,
    sanitize_pasted_text,
)
from .render import CYAN, DIM, RESET, auto_color
from .tui.controller import PanelController
from .tui.editor_keys import apply_escape_sequence
from .tui.viewport_keys import ViewportKeyRouting
from .tui.editor_types import ReplControl, TerminalSubmission
from .tui.editor_session import (
    EditSession,
    apply_session_escape,
    click_input_cursor,
)
from .tui.history_navigation import navigate_history
from .tui.mouse import (
    MOUSE_DISABLE,
    MOUSE_ENABLE,
    MouseEvent,
    parse_cursor_position,
    parse_sgr_mouse,
    parse_x10_mouse,
)
from .tui.suggestion_menu import SuggestionMenu
from .prompt_writer import (
    IDLE_PROMPT,
    MENU_ROWS,
    RUNNING_PROMPT,
    PromptWriter,
    _display_width,
    _input_rule,
    _pad_display,
    _stdout_write,
    _truncate_display,
)

RUNNING_HINT = (
    "  （任务运行中：Enter=插话，Alt+Enter=排队下一条，Esc/Ctrl-C 中止；"
    "Ctrl+V=粘贴图片；/thinking 展开思考，/plan 查看计划，"
    "/tool-output <编号> 展开输出，"
    "/jobs 管理后台任务，/queue 管理队列，/stop 中止，/exit 退出）"
)

def _mouse_debug(message: str) -> None:
    """Opt-in mouse diagnostics; never affects the editor state machine."""
    path = os.environ.get("KRELCODE_UI_DEBUG")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{time.time():.3f} mouse {message}\n")
    except OSError:
        return


class TerminalLineEditor(ViewportKeyRouting):
    """零依赖字符级编辑器：多行编辑、历史搜索、粘贴和 slash 候选。"""

    _apply_escape_sequence = staticmethod(apply_escape_sequence)

    BRACKETED_PASTE_ON = "\x1b[?2004h"
    BRACKETED_PASTE_OFF = "\x1b[?2004l"
    PASTE_END = b"\x1b[201~"
    PASTE_LIMIT = 1_000_000
    COMPLETE_ESCAPE_SEQUENCES = frozenset({
        b"[A", b"OA", b"[B", b"OB", b"[D", b"OD", b"[C", b"OC",
        b"[H", b"OH", b"[1~", b"[7~", b"[F", b"OF", b"[4~", b"[8~",
        b"[3~", b"[3;5~", b"[5~", b"[6~", b"[200~", b"[Z", b"[13;2u", b"[13;3u",
        b"[27;2;13~", b"[27;3;13~",
        b"b", b"B", b"f", b"F", b"d", b"D", b"y", b"Y", b"z", b"Z",
        b"[1;5D", b"[1;5C", b"[1;3D", b"[1;3C", b"[45;6u",
        b"\x1d", b"\x7f", b"\r", b"\n",
    })

    def __init__(self, prompt: PromptWriter,
                 suggest: Callable[[str], list[tuple[str, str]]],
                 color: bool = False,
                 history: Optional[InputHistory] = None,
                 panels: Optional[PanelController] = None,
                 on_diff_pager_change: Optional[Callable[[], None]] = None,
                 mouse_reporting: bool = False,
                 on_mouse_click: Optional[Callable[[MouseEvent], bool]] = None,
                 on_copy: Optional[Callable[[], bool]] = None,
                 on_overlay_key: Optional[Callable[[str], bool]] = None,
                 on_viewport_key: Optional[Callable[[str], bool]] = None,
                 viewport_search_active: Optional[Callable[[], bool]] = None,
                 on_external_editor: Optional[
                     Callable[[str], Optional[str]]] = None,
                 ) -> None:
        self._prompt = prompt
        self._suggest = suggest
        self._color = color
        self._history = history if history is not None else InputHistory()
        self._panels = panels
        self._mouse_reporting = mouse_reporting
        self._on_mouse_click = on_mouse_click
        self._on_copy = on_copy
        self._on_overlay_key = on_overlay_key
        self._on_viewport_key = on_viewport_key
        self._viewport_search_active = viewport_search_active
        self._on_external_editor = on_external_editor
        self._session: Optional[EditSession] = None
        self._jump_mode: Optional[str] = None
        self._diff_pager: Optional[DiffPager] = None
        self._on_diff_pager_change = on_diff_pager_change
        self._pending_input = bytearray()
        self._pending_images: list[ImageRef] = []
        self._suggestions = SuggestionMenu()

    def set_diff_pager(self, pager: Optional[DiffPager]) -> None:
        self._diff_pager = pager

    def _handle_diff_key(self, key: str) -> Optional[ReplControl]:
        pager = self._diff_pager
        if pager is None or not pager.active:
            return None
        action = pager.handle_key(key)
        if action == "approve":
            return ReplControl.APPROVE_DIFF
        if action == "reject":
            return ReplControl.REJECT_DIFF
        if self._on_diff_pager_change is not None:
            self._on_diff_pager_change()
        return None

    @property
    def available(self) -> bool:
        return bool(termios and tty and sys.stdin.isatty())

    def readline(
        self, prompt_text: Callable[[], str],
    ) -> str | TerminalSubmission | ReplControl:
        if not self.available:
            return input("")
        assert termios is not None and tty is not None
        fd = sys.stdin.fileno()
        terminal_restore.capture(fd)
        terminal_restore.install_exit_hooks()
        old_settings = termios.tcgetattr(fd)
        editor_settings = termios.tcgetattr(fd)
        # tty.setcbreak() defaults to TCSAFLUSH and discards bytes typed after
        # the prompt appears but before this reader reaches raw mode.
        editor_settings[3] &= ~(termios.ECHO | termios.ICANON)
        control_chars = list(editor_settings[6])
        control_chars[termios.VMIN] = 1
        control_chars[termios.VTIME] = 0
        editor_settings[6] = control_chars
        # 保留输出处理（\n 正常换行），但不让 Ctrl-C 绕过 finally 恢复终端。
        # Enter 保持 CR，Ctrl-J 才是 LF；否则终端 ICRNL 后两者无法区分，
        # 会把普通 Enter 错当成多行插入。
        editor_settings[0] &= ~getattr(termios, "ICRNL", 0)
        editor_settings[3] &= ~termios.ISIG
        # Disable line-discipline extensions so Ctrl-V (clipboard image) and
        # other editor control keys arrive as bytes instead of LNEXT quoting.
        editor_settings[3] &= ~getattr(termios, "IEXTEN", 0)
        # Ctrl-O is the panel-focus key. In cbreak mode the terminal driver may
        # otherwise interpret it as VDISCARD and silently drop it.
        if hasattr(termios, "VDISCARD"):
            editor_settings[6][termios.VDISCARD] = b"\x00"
        if hasattr(termios, "VLNEXT"):
            editor_settings[6][termios.VLNEXT] = b"\x00"
        termios.tcsetattr(fd, termios.TCSANOW, editor_settings)
        self._set_bracketed_paste(fd, True)
        if self._panels is not None:
            # Mouse reporting captures click-drag and prevents the terminal
            # emulator's native text selection/copy.  Clear stale state and
            # only opt in when explicitly requested.
            self._set_mouse_reporting(fd, False)
            if self._mouse_reporting:
                self._set_mouse_reporting(fd, True)
        self._session = EditSession()
        buffer = self._session.buffer
        self._jump_mode = None
        self._pending_images = []
        search: Optional[HistorySearch] = None
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._history.reset_navigation()
        try:
            while True:
                data = self._read_one(fd)
                if not data:
                    raise EOFError
                pager = self._diff_pager
                if pager is not None and pager.active:
                    if data == b"\x1b":
                        sequence = self._read_escape_sequence(fd)
                        if (
                            parse_sgr_mouse(sequence) is not None
                            or parse_x10_mouse(sequence) is not None
                        ):
                            self._refresh(prompt_text(), buffer, search=search)
                            continue
                        key = {
                            b"": "escape",
                            b"[A": "up", b"OA": "up",
                            b"[B": "down", b"OB": "down",
                            b"[C": "]", b"OC": "]",
                            b"[D": "[", b"OD": "[",
                            b"[5~": "pageup", b"[6~": "pagedown",
                            b"[H": "home", b"OH": "home",
                            b"[F": "end", b"OF": "end",
                            b"[Z": "shift-tab", b"\t": "tab",
                        }.get(sequence, "")
                    else:
                        char = decoder.decode(data)
                        if not char:
                            continue
                        if char == "\x03":
                            return ReplControl.INTERRUPT
                        key = {
                            "\r": "enter", "\n": "enter",
                            "\t": "tab", "\x7f": "b",
                        }.get(char, char)
                    control = self._handle_diff_key(key)
                    if control is not None:
                        return control
                    self._refresh(prompt_text(), buffer, search=search)
                    continue
                if data == b"\x1b":
                    sequence = self._read_escape_sequence(fd)
                    if (
                        not self.search_active()
                        and sequence in (b"[A", b"OA", b"[B", b"OB")
                        and self._suggestions.move(
                            -1 if sequence in (b"[A", b"OA") else 1)
                    ):
                        self._refresh(prompt_text(), buffer, search=search)
                        continue
                    if self.search_active():
                        # 搜索态：Esc 关闭，其它转写区键照常
                        if self.route_viewport(
                            "search-close" if sequence == b""
                            else self.viewport_key_for(sequence)
                        ):
                            self._refresh(prompt_text(), buffer, search=search)
                            continue
                    viewport_key = self.viewport_key_for(sequence)
                    if viewport_key and self.route_viewport(viewport_key):
                        self._refresh(prompt_text(), buffer, search=search)
                        continue
                    if sequence.startswith((b"[<", b"[M")):
                        _mouse_debug(
                            f"escape={sequence.hex()} "
                            f"reporting={self._mouse_reporting} "
                            f"panels={self._panels is not None}")
                    if self._on_overlay_key is not None:
                        overlay_key = (
                            self._panels.key_from_escape(sequence)
                            if self._panels is not None else "")
                        overlay_key = {
                            b"[5~": "pageup", b"[6~": "pagedown",
                        }.get(sequence, overlay_key)
                        if overlay_key and self._on_overlay_key(overlay_key):
                            self._refresh(prompt_text(), buffer, search=search)
                            continue
                    if sequence == b"[200~":
                        pasted = self._read_bracketed_paste(fd)
                        if search is not None:
                            search.query += pasted.replace("\n", " ")
                            self._run_history_search(search, buffer)
                        else:
                            self._session.paste(pasted)
                        self._refresh(prompt_text(), buffer, search=search)
                        continue
                    if sequence == b"\x1d":
                        self._jump_mode = "backward"
                        self._refresh(prompt_text(), buffer)
                        continue
                    if sequence in (b"[5~", b"[6~"):
                        size = shutil.get_terminal_size((80, 24))
                        self._session.page_scroll(
                            -1 if sequence == b"[5~" else 1, size.columns - 1, size.lines)
                        self._refresh(prompt_text(), buffer)
                        continue
                    if self._panels is not None:
                        cursor = parse_cursor_position(sequence)
                        if cursor is not None:
                            self._panels.set_cursor_origin(
                                cursor[0], self._prompt.cursor_row_relative)
                            self._refresh(prompt_text(), buffer, search=search)
                            continue
                        mouse_event = (
                            (parse_sgr_mouse(sequence)
                             or parse_x10_mouse(sequence))
                            if self._mouse_reporting else None
                        )
                        if mouse_event is not None:
                            _mouse_debug(f"event={mouse_event}")
                            terminal_size = shutil.get_terminal_size((80, 24))
                            if click_input_cursor(self._session, self._prompt, mouse_event,
                                                  columns=terminal_size.columns):
                                self._refresh(prompt_text(), buffer, search=search)
                                continue
                            self._panels.set_prompt_origin(
                                terminal_size.lines,
                                self._prompt.rendered_rows,
                            )
                            handled = (
                                self._on_mouse_click(mouse_event)
                                if self._on_mouse_click is not None else False
                            )
                            if handled:
                                # AltScreen already rendered the selection or
                                # scroll change. Refreshing the prompt here
                                # would call set_input() and clear the active
                                # selection before a drag can finish.
                                continue
                            self._panels.handle_mouse(sequence)
                            self._refresh(prompt_text(), buffer, search=search)
                            continue
                        panel_key = self._panels.key_from_escape(sequence)
                        if self._panels.handle_key(panel_key):
                            self._refresh(prompt_text(), buffer, search=search)
                            continue
                    if search is not None:
                        if sequence in (b"", b"G"):
                            search.cancel(buffer)
                            search = None
                        elif sequence in (b"\r", b"\n"):
                            search = None
                        else:
                            handled, queue_next = apply_session_escape(
                                self._session, sequence)
                            if handled:
                                if queue_next:
                                    return TerminalSubmission(
                                        self._session.expanded_text(),
                                        queue_next=True,
                                        images=tuple(self._pending_images),
                                    )
                                self._refresh(prompt_text(), buffer)
                                continue
                            escaped = self._apply_escape_sequence(
                                sequence,
                                buffer,
                                images=tuple(self._pending_images),
                            )
                            if escaped is not None:
                                if isinstance(escaped, TerminalSubmission):
                                    return TerminalSubmission(
                                        self._session.expanded_text(),
                                        queue_next=escaped.queue_next,
                                        images=escaped.images,
                                    )
                                return escaped
                            search = None
                        self._refresh(prompt_text(), buffer)
                        continue
                    handled, queue_next = apply_session_escape(
                        self._session, sequence)
                    if handled:
                        if queue_next:
                            return TerminalSubmission(
                                self._session.expanded_text(),
                                queue_next=True,
                                images=tuple(self._pending_images),
                            )
                        self._refresh(prompt_text(), buffer)
                        continue
                    escaped = self._apply_escape_sequence(
                        sequence,
                        buffer,
                        images=tuple(self._pending_images),
                    )
                    if escaped is not None:
                        if isinstance(escaped, TerminalSubmission):
                            return TerminalSubmission(
                                self._session.expanded_text(),
                                queue_next=escaped.queue_next,
                                images=escaped.images,
                            )
                        return escaped
                    self._navigate_history(sequence, buffer, visual=True)
                    self._refresh(prompt_text(), buffer)
                    continue
                char = decoder.decode(data)
                if not char:
                    continue
                if self.search_active():
                    if char in ("\x1b", "\x03"):
                        self.route_viewport("search-close")
                    elif char in ("\r", "\n"):
                        self.route_viewport("search-next")
                    elif char in ("\x7f", "\x08"):
                        self.route_viewport("search-backspace")
                    elif char >= " ":
                        self.route_viewport(f"search-text:{char}")
                    self._refresh(prompt_text(), buffer, search=search)
                    continue
                if char == "\x06" and self.route_viewport("search"):
                    self._refresh(prompt_text(), buffer, search=search)
                    continue
                if self._on_overlay_key is not None and self._on_overlay_key(char):
                    self._refresh(prompt_text(), buffer, search=search)
                    continue
                if self._jump_mode is not None:
                    direction = self._jump_mode
                    self._jump_mode = None
                    if char >= " ":
                        self._session.jump_to(char, direction)
                        self._refresh(prompt_text(), buffer)
                        continue
                if char == "\x1d":
                    self._jump_mode = "forward"
                    self._refresh(prompt_text(), buffer)
                    continue
                if search is not None:
                    if char == "\x12":            # Ctrl-R：继续向更旧匹配
                        search.cycle(self._history)
                        if search.matched:
                            buffer.set_text(search.match_text)
                    elif char in ("\x07", "\x03"):
                        if char == "\x03":
                            return ReplControl.INTERRUPT
                        search.cancel(buffer)
                        search = None
                    elif char in ("\x7f", "\x08"):
                        if search.query:
                            search.query = search.query[:-1]
                            self._run_history_search(search, buffer)
                    elif char == "\r":
                        search = None          # Enter 只接受匹配，不立刻提交
                    elif char >= " " and char != "\x7f":
                        search.query += char
                        self._run_history_search(search, buffer)
                    self._refresh(prompt_text(), buffer, search=search)
                    continue
                if (self._panels is not None and self._panels.focused
                        and char not in ("\x03", "\x0f", "\t")):
                    # Panel focus is modal: Enter returns to the editor and all
                    # other editing keys are consumed instead of mutating text.
                    self._panels.handle_key(
                        "enter" if char == "\r" else "")
                    self._refresh(prompt_text(), buffer, search=search)
                    continue
                if char == "\r":
                    self._swallow_crlf_tail(fd)
                    return TerminalSubmission(
                        self._session.expanded_text(),
                        images=tuple(self._pending_images),
                    )
                if char == "\n":               # Ctrl-J：插入换行
                    self._session.insert("\n")
                if char in ("\x7f", "\x08"):
                    self._session.backspace()
                elif char == "\x04":             # Ctrl-D
                    if not buffer.text:
                        raise EOFError
                    self._session.delete()
                elif char == "\x03":             # Ctrl-C（通常由 ISIG 先行处理）
                    if self._on_copy is not None and self._on_copy():
                        self._refresh(prompt_text(), buffer, search=search)
                        continue
                    return ReplControl.INTERRUPT
                elif char == "\x01":             # Ctrl-A
                    buffer.move_home()
                elif char == "\x05":             # Ctrl-E
                    buffer.move_end()
                elif char == "\x02":             # Ctrl-B
                    self._session.move_left()
                elif char == "\x06":             # Ctrl-F
                    self._session.move_right()
                elif char == "\x0b":             # Ctrl-K
                    self._session.kill_to_end()
                elif char == "\x15":             # Ctrl-U
                    self._session.kill_to_start()
                elif char == "\x17":             # Ctrl-W
                    self._session.kill_word_before()
                elif char == "\x19":             # Ctrl-Y
                    self._session.yank()
                elif char == "\x1f":             # Ctrl-_
                    self._session.undo()
                elif char == "\x07":             # Ctrl-G
                    edited = (
                        self._on_external_editor(self._session.expanded_text())
                        if self._on_external_editor is not None else None
                    )
                    if edited is not None:
                        self._session.set_text(edited)
                elif char == "\x10":             # Ctrl-P
                    self._navigate_history(b"[A", buffer)
                elif char == "\x0e":             # Ctrl-N
                    self._navigate_history(b"[B", buffer)
                elif char == "\x12":             # Ctrl-R
                    search = HistorySearch.begin(buffer)
                    self._run_history_search(search, buffer)
                elif char == "\x0f":             # Ctrl-O
                    if self._panels is not None:
                        self._panels.handle_key("ctrl-o")
                elif char == "\x16":             # Ctrl-V: clipboard image
                    image = read_clipboard_image()
                    if image is not None and len(self._pending_images) < MAX_IMAGES:
                        self._pending_images.append(image)
                        self._session.insert(f"[图片 {len(self._pending_images)}]")
                elif char == "\t":
                    if (self._panels is not None
                            and self._panels.handle_key("tab")):
                        pass
                    else:
                        self._complete(buffer)
                elif char >= " " and char != "\x7f":
                    self._session.insert(char)
                self._refresh(prompt_text(), buffer, search=search)
        finally:
            if self._panels is not None:
                self._set_mouse_reporting(fd, False)
            self._set_bracketed_paste(fd, False)
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

    def _swallow_crlf_tail(self, fd: int) -> None:
        """丢掉紧跟 CR 的单个 LF。

        Enter 在本编辑器里是 CR、Ctrl-J 是 LF。粘贴以 CRLF 结尾的文本、或者某个
        终端/包装层重新打开了 ICRNL 时，提交后还会剩下一个 LF —— 它会在下一次
        输入里插入一个空行，看起来像"回车两次"。只吞一个字符，且必须立即可读。
        """
        if self._pending_input:
            if bytes(self._pending_input[:1]) == b"\n":
                del self._pending_input[:1]
            return
        try:
            ready = select.select([fd], [], [], 0.0)[0]
        except (OSError, ValueError):
            return
        if not ready:
            return
        try:
            data = os.read(fd, 1)
        except OSError:
            return
        if data == b"\n":
            return
        if not data:
            return
        if data == b"\r":                 # \r\n 的 CR 已经在输入里
            return
        self._pending_input = bytearray(data)

    def _read_one(self, fd: int) -> bytes:
        if self._pending_input:
            data = bytes(self._pending_input[:1])
            del self._pending_input[:1]
            return data
        return os.read(fd, 1)

    def _read_escape_sequence(self, fd: int) -> bytes:
        """读取 ESC 后紧跟的控制序列；其他终端转义自然忽略。"""
        sequence = bytearray()
        while len(sequence) < 32:
            if not self._pending_input and not select.select(
                [fd], [], [], 0.01
            )[0]:
                break
            sequence.extend(self._read_one(fd))
            raw = bytes(sequence)
            if raw in TerminalLineEditor.COMPLETE_ESCAPE_SEQUENCES:
                break
            if parse_cursor_position(raw) is not None:
                break
            if raw.startswith(b"[<") and raw[-1:] in (b"M", b"m"):
                break
            if raw.startswith(b"[M") and len(raw) >= 5:
                break
        return bytes(sequence)

    def _read_bracketed_paste(self, fd: int) -> str:
        """读取到 Bracketed paste 结束标记，并返回净化后的文本。"""
        payload = bytearray()
        carry = b""
        limit_reached = False

        def append_limited(segment: bytes) -> None:
            nonlocal limit_reached
            remaining = self.PASTE_LIMIT - len(payload)
            if remaining > 0:
                payload.extend(segment[:remaining])
            if len(segment) > max(0, remaining):
                limit_reached = True

        while True:
            if self._pending_input:
                chunk = bytes(self._pending_input)
                self._pending_input.clear()
            else:
                ready = select.select([fd], [], [], 10.0)[0]
                if not ready:
                    append_limited(carry)
                    break
                chunk = os.read(fd, 4096)
            if not chunk:
                append_limited(carry)
                break

            data = carry + chunk
            marker_index = data.find(self.PASTE_END)
            if marker_index >= 0:
                self._pending_input = bytearray(
                    data[marker_index + len(self.PASTE_END):])
                append_limited(data[:marker_index])
                break
            safe_length = max(0, len(data) - len(self.PASTE_END) + 1)
            append_limited(data[:safe_length])
            carry = data[safe_length:]
        text = payload.decode("utf-8", errors="replace")
        text = sanitize_pasted_text(text)
        if limit_reached:
            text += "\n[粘贴内容过大，已截断]"
        return text

    @staticmethod
    def _set_mouse_reporting(fd: int, enabled: bool) -> None:
        try:
            os.write(fd, (MOUSE_ENABLE if enabled else MOUSE_DISABLE).encode("ascii"))
        except OSError:
            pass
    @staticmethod
    def _set_bracketed_paste(fd: int, enabled: bool) -> None:
        sequence = (TerminalLineEditor.BRACKETED_PASTE_ON if enabled
                    else TerminalLineEditor.BRACKETED_PASTE_OFF)
        try:
            os.write(fd, sequence.encode("ascii"))
        except OSError:
            pass

    def _run_history_search(
        self,
        search: HistorySearch,
        buffer: EditBuffer,
    ) -> bool:
        search.match_index = None
        matched = search.find(self._history)
        if matched:
            buffer.set_text(search.match_text)
        return matched
    def _navigate_history(
        self,
        sequence: bytes,
        buffer: EditBuffer | list[str],
        *,
        visual: bool = False,
    ) -> bool:
        return navigate_history(
            self, sequence, buffer, visual=visual)

    def _complete(self, buffer: EditBuffer | list[str]) -> None:
        if isinstance(buffer, list):
            state = EditBuffer("".join(buffer))
        else:
            state = buffer
        suggestions = self._suggest(state.text)
        self._suggestions.sync(suggestions)
        matches = [name for name, _ in suggestions]
        selected = self._suggestions.selected()
        if selected is not None:
            state.set_text(selected[0] + " ")
            if isinstance(buffer, list):
                buffer[:] = list(state.text)
            return
        if not matches:
            return
        if len(matches) == 1:
            state.set_text(matches[0] + " ")
        else:
            common = os.path.commonprefix(matches)
            if len(common) > len(state.text):
                state.set_text(common)
        if isinstance(buffer, list):
            buffer[:] = list(state.text)

    def _refresh(
        self,
        prompt_text: str,
        buffer: EditBuffer | list[str],
        *,
        search: Optional[HistorySearch] = None,
    ) -> None:
        state = EditBuffer("".join(buffer)) if isinstance(buffer, list) else buffer
        source_lines = state.text.split("\n")
        indent = " " * _display_width(prompt_text)
        rendered_lines = [prompt_text + source_lines[0]]
        rendered_lines.extend(indent + line for line in source_lines[1:])

        matches = [] if "\n" in state.text else self._suggest(state.text)
        self._suggestions.sync(matches)
        columns = shutil.get_terminal_size((80, 24)).columns
        lines: list[str] = []
        if search is not None:
            match = search.match_text if search.matched else "无匹配"
            status = f"  (reverse-i-search) `{search.query}`: {match}"
            if self._color:
                status = f"{DIM}{status}{RESET}"
            lines.append(_truncate_display(status, max(1, columns - 1)))
        lines.extend(self._suggestions.render(
            matches,
            indent=indent,
            columns=columns,
            color=self._color,
            cyan=CYAN,
            reset=RESET,
            truncate=_truncate_display,
        ))
        cursor_line, _ = state.cursor_line_column()
        line_start = state.text.rfind("\n", 0, state.cursor) + 1
        cursor_text = state.text[line_start:state.cursor]
        # 多行输入的第二行起也带 prompt 宽度的缩进；光标列必须算上它，
        # 否则原生化重绘和 alt-screen 的视觉行都会错位。
        cursor_column = _display_width(prompt_text) + _display_width(cursor_text)
        if self._panels is not None:
            layout = self._panels.render(max(1, columns - 1))
            self._prompt.set_panels(
                layout.lines if self._panels.dock_visible else (),
                redraw=False,
            )
        self._prompt.update(
            "\n".join(rendered_lines),
            lines,
            cursor_row=cursor_line,
            cursor_column=cursor_column,
        )


def quick_task_status(content: str, *, is_error: bool) -> str:
    """One-line shell shortcut status: first meaningful output line, bounded."""
    lines = [
        " ".join(line.split()) for line in str(content or "").splitlines()
        if line.strip()
    ]
    preview = next(
        (line for line in lines if not line.startswith("exit_code:")),
        lines[0] if lines else "无输出",
    )
    return (
        f"shell · {'失败' if is_error else '完成'}"
        f" · {preview[:100]}"
    )


__all__ = [
    "CYAN",
    "DIM",
    "IDLE_PROMPT",
    "MENU_ROWS",
    "PanelController",
    "quick_task_status",
    "PromptWriter",
    "RESET",
    "RUNNING_HINT",
    "RUNNING_PROMPT",
    "ReplControl",
    "TerminalLineEditor",
    "TerminalSubmission",
    "_display_width",
    "_input_rule",
    "_pad_display",
    "_stdout_write",
    "_truncate_display",
    "auto_color",
]
