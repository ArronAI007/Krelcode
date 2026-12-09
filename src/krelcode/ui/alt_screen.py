"""Application-owned fullscreen terminal backend.

The native terminal mode leaves scrollback, selection, and text copying to the
terminal emulator.  This backend instead owns a bounded viewport, transcript,
selection state, wheel handling, and clipboard writes while keeping the REPL
editor as the input authority.
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Callable, Optional, TextIO

from .prompt_writer import PromptWriter, _display_width
from .input_view import InputClickMixin, InputWindow
from .tui.dock import BottomDock, InputDock, PanelDock, Status
from .render import DIM, RESET, auto_color
from .terminal_markdown import render_markdown
from .tui.components import LineCache, Thinking, Transcript
from .tui.scrollbar import scrollbar_cell, scrollbar_visible
from .tui.transcript_search import SearchState
from . import terminal_restore as restore_hooks
from .tui.mouse import (
    MOUSE_DISABLE,
    MOUSE_ENABLE,
    MouseEvent,
)
from .tui.selection import MouseController, SelectionController, SelectionPoint
from .tui.text import (
    apply_selection_highlight,
    split_ansi_columns,
    _slice_display,
    fit_line,
    strip_ansi,
    visible_width,
    wrap_line,
)
from .tui.viewport import Viewport, ViewportFieldsMixin

ENTER_ALT_SCREEN = "\x1b[?1049h"
LEAVE_ALT_SCREEN = "\x1b[?1049l"
# 鼠标模式只有一处定义（`tui.mouse`）：全屏页与行编辑器共用同一组，
# 否则编辑器初始化时会把 1002（拖动）降级掉，拖选就永远收不到事件。
ENABLE_BUTTON_MOUSE = MOUSE_ENABLE
DISABLE_BUTTON_MOUSE = MOUSE_DISABLE
SYNC_BEGIN = "\x1b[?2026h"
SYNC_END = "\x1b[?2026l"
CLEAR_SCREEN = "\x1b[2J\x1b[H"
HIDE_CURSOR = "\x1b[?25l"
SHOW_CURSOR = "\x1b[?25h"
_REWRITE_RE = re.compile(r"\r\x1b\[2K")

@dataclass
class ThinkingBlock:
    row: int
    content: str
    #: 默认折叠（pi 的 hideThinkingBlock=true）；Ctrl+T / 点击 / /thinking 展开
    expanded: bool = False

class _TranscriptWriter(io.TextIOBase):
    """print()/sys.stdout 的转发器：写入会话区而不是直接落到终端。"""

    def __init__(self, surface: "AltScreenSurface") -> None:
        self.surface = surface
    def isatty(self) -> bool:
        return True
    def writable(self) -> bool:
        return True
    def write(self, text: str) -> int:
        self.surface.write_transcript(text)
        return len(text)

class AltScreenSurface(ViewportFieldsMixin):
    """Fullscreen viewport with application-owned scrolling and selection."""

    # 退出时回填到主屏幕的最大行数；更早的内容省略，避免刷屏整屏历史。
    FINAL_DUMP_MAX_LINES = 200
    def __init__(
        self,
        *,
        write: Optional[Callable[[str], None]] = None,
        clipboard: Optional[Callable[[str], bool]] = None,
        color: Optional[bool] = None,
        scrollbar: str = "auto",
        exit_output: str = "transcript",
        show_thinking: bool = False,
    ) -> None:
        self._terminal_stream = sys.stdout
        self._terminal_write = write or self._write_terminal
        self._clipboard = clipboard or self._system_clipboard
        self._color = auto_color() if color is None else color
        self._active = False
        self._old_stdout: Optional[TextIO] = None
        self._proxy = _TranscriptWriter(self)
        self.transcript: list[str] = []
        # 启动横幅所在的行号：退出回填时跳过（见 write_transcript/stop）
        self._header_rows: set[int] = set()
        self._pending = ""
        self.viewport = Viewport()
        self._viewport_width = 1
        self._clickables: dict[int, tuple[str, str]] = {}
        self._thinking_blocks: dict[int, ThinkingBlock] = {}
        self._thinking_turn_text = ""
        self._latest_thinking_row: Optional[int] = None
        self._thinking_segment_active = False
        self._visible_clickables: dict[int, tuple[str, str]] = {}
        self._on_click: Optional[Callable[[str, str], bool]] = None
        self.selection = SelectionController()
        self.mouse = MouseController(self.selection)
        self._last_render = ""
        #: 上一帧真正画到屏幕上的行（差量重绘用；None 表示还没画过）
        self._painted_rows: Optional[list[str]] = None
        # 流式输出：每行渲染结果按对象身份缓存，配合帧节流（见 render/flush）
        self._line_cache = LineCache()
        self._last_frame_at = 0.0
        self._frame_pending = False
        self._flush_handle: Optional[asyncio.TimerHandle] = None
        self.notice_text = ""
        # 滚动条：auto（内容超出才显示）/ always / hidden
        self.scrollbar = (
            scrollbar if scrollbar in {"auto", "always", "hidden"} else "auto")
        # 退出输出：transcript（回填会话）/ resume-hint（只留一行恢复提示）
        self.exit_output = (
            exit_output if exit_output in {"transcript", "resume-hint"}
            else "transcript")
        self.exit_hint = ""
        #: 推理块默认是否展开（[ui].show_thinking）
        self.show_thinking = bool(show_thinking)
        # 转写区搜索（Ctrl+F）与提示消息跳转（Ctrl+Shift+↑/↓）
        self.search = SearchState()
        self._prompt_rows: list[int] = []

        self.input_text = ""
        self.input_visible = False
        self.input_rows = 1
        self._input_window = InputWindow((), 0, 0, 0, 0)
        self.input_cursor_row = 0
        self.input_cursor_column = 0
        self.status = ""
        self.panels: tuple[str, ...] = ()
        self.suggestions: tuple[str, ...] = ()

    def _write_terminal(self, text: str) -> None:
        self._terminal_stream.write(text)
        self._terminal_stream.flush()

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

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> None:
        if self._active:
            return
        self._active = True
        self.selection.clear()
        self._old_stdout = sys.stdout
        sys.stdout = self._proxy
        restore_hooks.mark_alt_screen(True)
        self._painted_rows = None
        self._terminal_write(ENTER_ALT_SCREEN + ENABLE_BUTTON_MOUSE + SHOW_CURSOR)
        self.render(force=True)

    def stop(self, *, print_final: bool = True) -> None:
        if not self._active:
            return
        handle = self._flush_handle
        if handle is not None:
            cancel = getattr(handle, "cancel", None)
            if callable(cancel):
                cancel()
            self._flush_handle = None
        self._flush_pending()
        final = "\n".join(
            strip_ansi(line)
            for index, line in enumerate(self.transcript)
            if index not in self._header_rows
        ).rstrip()
        if self.FINAL_DUMP_MAX_LINES and final.count("\n") + 1 > (
                self.FINAL_DUMP_MAX_LINES):
            kept = final.split("\n")[-self.FINAL_DUMP_MAX_LINES:]
            final = "…（更早的内容已省略）\n" + "\n".join(kept)
        if print_final and self.exit_output == "resume-hint":
            final = self.exit_hint or "会话已保存 · 用 krelcode --resume 继续"
        restore_hooks.mark_alt_screen(False)
        self._terminal_write(DISABLE_BUTTON_MOUSE + LEAVE_ALT_SCREEN + RESET)
        if self._old_stdout is not None:
            sys.stdout = self._old_stdout
            self._old_stdout = None
        self.selection.clear()
        self._active = False
        if print_final and final:
            self._terminal_write(final + "\n")

    def set_click_handler(
        self,
        callback: Callable[[str, str], bool],
    ) -> None:
        self._on_click = callback

    def _content_lines(self) -> list[str]:
        lines, _clicks = self._render_content()
        return lines

    def _render_content(
        self,
        columns: int = 0,
    ) -> tuple[list[str], dict[int, tuple[str, str]]]:
        source = (
            [*self.transcript, self._pending]
            if self._pending else list(self.transcript)
        )
        thinking = {
            row: Thinking(row, block.content, block.expanded, self._color)
            for row, block in self._thinking_blocks.items()
        }
        self._line_cache.prune(len(source))
        return Transcript(
            source, thinking, self._clickables, lines=self._line_cache,
        ).render(columns)

    # ---- 搜索（状态在 SearchState，这里只做渲染与滚动）-------------------
    @property
    def search_active(self) -> bool:
        return self.search.active

    def begin_search(self) -> None:
        self.search.begin()
        self.input_visible = True
        self.render(force=True)

    def close_search(self) -> None:
        self.search.close()
        self.render(force=True)

    def search_step(self, delta: int) -> None:
        if self.search.step(delta):
            self._select_match()

    def _search_content(self) -> list[str]:
        content, _clicks = self._render_content(self._viewport_width)
        return content

    def _select_match(self) -> None:
        row = self.search.current_row
        if row is not None:
            self.viewport.scroll_to(row)
        self.render(force=True)

    def mark_prompt(self) -> None:
        """记录一条用户提示所在的行（Ctrl+Shift+↑/↓ 跳转用）。"""
        row = len(self.transcript) - 1
        if row >= 0:
            self._prompt_rows.append(row)

    def _prompt_jump(self, step: int) -> bool:
        if not self._prompt_rows:
            return False
        current = self.viewport.top
        candidates = (
            [row for row in self._prompt_rows if row > current]
            if step > 0 else
            [row for row in self._prompt_rows if row < current]
        )
        if not candidates:
            return False
        target = min(candidates) if step > 0 else max(candidates)
        self.follow_end = False
        self.viewport.scroll_to(target)
        self.render(force=True)
        return True

    def _scrollbar_visible(self, columns: int = 0) -> bool:
        del columns
        return scrollbar_visible(
            self.scrollbar, len(self.viewport.content), self._viewport_height)

    def _scrollbar_cell(self, index: int) -> str:
        return scrollbar_cell(
            self.viewport.top, len(self.viewport.content),
            self._viewport_height, index)

    def mark_tool(self, index: int) -> None:
        self._mark_current("tool", str(index))

    def mark_thinking(self) -> None:
        if self._pending:
            self._flush_pending()
        row = len(self.transcript) - 1
        if row < 0:
            return
        self._thinking_blocks[row] = ThinkingBlock(
            row=row,
            content=self._thinking_turn_text.strip("\n"),
            expanded=self.show_thinking,
        )
        self._latest_thinking_row = row
        self._thinking_segment_active = False
        self._clickables[row] = ("thinking", str(row))
        self.render()

    def begin_thinking_turn(self) -> None:
        self._thinking_turn_text = ""
        self._latest_thinking_row = None
        self._thinking_segment_active = False

    def append_thinking_delta(self, text: str) -> None:
        if not text:
            return
        if self._latest_thinking_row is not None:
            if not self._thinking_segment_active:
                self._thinking_turn_text = (
                    self._thinking_turn_text.rstrip("\n") + "\n\n" + text
                )
                self._thinking_segment_active = True
            else:
                self._thinking_turn_text += text
            block = self._thinking_blocks.get(self._latest_thinking_row)
            if block is not None:
                block.content = self._thinking_turn_text.strip("\n")
                if block.expanded:
                    self.render()
        else:
            self._thinking_turn_text += text

    def toggle_thinking(self, row: int) -> bool:
        block = self._thinking_blocks.get(row)
        if block is None or not block.content.strip():
            return False
        block.expanded = not block.expanded
        if block.expanded:
            self.follow_end = False
            self.scroll_top = self._virtual_row_for_block(row)
        self.render()
        return True

    def toggle_all_thinking(self) -> bool:
        """Ctrl+T：折叠/展开全部推理块（pi 的 app.thinking.toggle）。"""
        if not self._thinking_blocks:
            return False
        target = not all(
            block.expanded for block in self._thinking_blocks.values())
        for block in self._thinking_blocks.values():
            block.expanded = target
        self.render(force=True)
        return True

    def toggle_latest_thinking(self) -> bool:
        if self._latest_thinking_row is None:
            return False
        return self.toggle_thinking(self._latest_thinking_row)

    def _virtual_row_for_block(self, row: int) -> int:
        offset = 0
        for earlier_row, block in self._thinking_blocks.items():
            if earlier_row >= row or not block.expanded:
                continue
            rendered = render_markdown(block.content, self._color)
            offset += len(rendered.splitlines())
        return max(0, row + offset)

    def _mark_current(self, kind: str, value: str) -> None:
        if self._pending:
            self._flush_pending()
        row = len(self.transcript) - 1
        if row >= 0:
            self._clickables[row] = (kind, value)
            self.render()

    def write_transcript(self, text: str, *, header: bool = False) -> None:
        """Append output; ``header=True`` marks startup chrome (the banner).

        Header rows are rendered like everything else but excluded from the
        final screen dump on exit: `stop(print_final=True)` restores the
        conversation to the terminal, and re-printing the logo there is noise.
        """
        if not text:
            return
        before_rows = len(self.transcript)
        remaining = text
        while remaining:
            match = _REWRITE_RE.search(remaining)
            if match is not None:
                before = remaining[:match.start()]
                self._append_fragment(before, commit=False)
                self._pending = ""
                remaining = remaining[match.end():]
                continue
            if "\r" in remaining and "\n" not in remaining:
                parts = remaining.split("\r")
                self._pending = parts[-1]
                remaining = ""
                continue
            self._append_fragment(remaining, commit=True)
            remaining = ""
        if header:
            self._header_rows.update(
                range(before_rows, len(self.transcript)))
        if self.follow_end:
            self.scroll_to_end(render=False)
        self.render()

    def _append_fragment(self, text: str, *, commit: bool) -> None:
        if not commit:
            self._pending += text
            return
        combined = self._pending + text
        parts = combined.split("\n")
        self._pending = parts.pop() if parts else ""
        for part in parts:
            self.transcript.append(part)

    def _flush_pending(self) -> None:
        if self._pending:
            self.transcript.append(self._pending)
            self._pending = ""

    def set_panels(self, lines: tuple[str, ...] | list[str]) -> None:
        self.panels = tuple(lines)
        self.render()

    def set_status(self, status: str) -> None:
        self.status = " ".join(status.split())
        self.render()

    def set_input(
        self,
        text: str,
        suggestions: tuple[str, ...] = (),
        *,
        cursor_row: int = 0,
        cursor_column: int = 0,
        visible: bool = True,
    ) -> None:
        # 用户开始输入后：临时的复制提示消失，选区高亮也清掉
        self.notice_text = ""
        self.selection.clear()
        self.input_text = text
        self.suggestions = suggestions
        self.input_cursor_row = max(0, cursor_row)
        self.input_cursor_column = max(0, cursor_column)
        self.input_visible = visible
        self.input_rows = max(1, len(text.split("\n")))
        self.render()

    def hide_input(self) -> None:
        self.input_visible = False
        self.render()

    def scroll_by(self, lines: int) -> None:
        self.selection.clear()
        self.viewport.set_content(self._content_lines())
        self.viewport.scroll_by(lines)
        self.render()

    def scroll_to_end(self, *, render: bool = True) -> None:
        self.viewport.set_content(self._content_lines())
        self.viewport.scroll_to_end()
        if render:
            self.render()

    def handle_viewport_key(self, key: str) -> bool:
        page = max(1, self._viewport_height - 1)
        if key == "search":
            self.begin_search()
            return True
        if key == "search-close":
            if self.search.active:
                self.search.close()
                self.render(force=True)
                return True
            return False
        if key in {"search-next", "search-prev"}:
            self.search_step(1 if key == "search-next" else -1)
            return True
        if key == "search-backspace":
            self.search.backspace(self._search_content(), self.viewport.top)
            self._select_match()
            return True
        if key.startswith("search-text:"):
            self.search.typed(
                key[len("search-text:"):], self._search_content(),
                self.viewport.top)
            self._select_match()
            return True
        if key == "toggle-thinking":
            return self.toggle_all_thinking()
        if key == "prompt-prev":
            return self._prompt_jump(-1)
        if key == "prompt-next":
            return self._prompt_jump(1)
        if self.search.active:
            return False
        if key == "pageup":
            self.scroll_by(-page)
            return True
        if key == "pagedown":
            self.scroll_by(page)
            return True
        if key == "home":
            self.viewport.scroll_to_start()
            self.render()
            return True
        if key == "end":
            self.scroll_to_end()
            return True
        return False

    def handle_mouse(self, event: MouseEvent) -> bool:
        return self.mouse.handle(
            event,
            viewport_height=self._viewport_height,
            point=self._point_for_event,
            scroll=self.scroll_by,
            activate=self._activate_click,
            copy=self._copy_selection,
            refresh=self.render,
        )

    def _point_for_event(self, event: MouseEvent) -> SelectionPoint:
        row = max(0, min(
            self._viewport_height - 1,
            event.y - 1,
        ))
        return SelectionPoint(
            row=self.scroll_top + row,
            column=max(0, event.x - 1),
        )

    def _activate_click(self, event: MouseEvent) -> None:
        screen_row = max(0, min(
            self._viewport_height - 1, event.y - 1))
        target = self._visible_clickables.get(screen_row)
        if target and self._on_click is not None:
            self._on_click(target[0], target[1])
            if target[0] == "tool":
                for row, value in tuple(self._clickables.items()):
                    if value == target:
                        self._clickables.pop(row, None)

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
            # pi 语义：逐行去掉行尾空白，避免复制出尾部填充空格
            selected.append(_slice_display(line, lo, hi).rstrip())
        text = "\n".join(selected).rstrip("\n")
        if not text:
            return
        copied = self._clipboard(text)
        # Also emit OSC 52: local pbcopy/xclip targets the host machine, while
        # an IDE/SSH terminal may own the user's actual clipboard.
        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        self._terminal_write(f"\x1b]52;c;{encoded}\x07")
        lines = text.count("\n") + 1
        source = "剪贴板" if copied else "OSC 52"
        self.notice(f"已复制 {lines} 行 · {len(text)} 字符（{source}）")

    #: 流式帧率上限（pi 用合并渲染请求达到同样效果）。未 force 的渲染在这个
    #: 窗口内只记一个"待画"标记，由下一帧或 flush() 落盘。
    FRAME_INTERVAL_SECONDS = 1 / 60

    def render(self, *, force: bool = False) -> None:
        if not self._active:
            return
        now = time.monotonic()
        remaining = self.FRAME_INTERVAL_SECONDS - (now - self._last_frame_at)
        if not force and remaining > 0:
            # 合并这一帧：登记待画，并在窗口结束时补一帧（尾帧不能丢，
            # 否则流式文本会停在半行）。
            self._frame_pending = True
            self._schedule_flush(remaining)
            return
        self._last_frame_at = now
        self._frame_pending = False
        columns, rows = shutil.get_terminal_size((80, 24))
        with_scrollbar = self._scrollbar_visible(columns)
        self._viewport_width = max(1, columns - (1 if with_scrollbar else 0))
        bottom = self._bottom_lines(columns)
        self._viewport_height = max(1, rows - len(bottom))
        content, clickables = self._render_content(self._viewport_width)
        self.viewport.set_content(content)
        self.viewport.sync()
        viewport = self.viewport.visible()
        self._visible_clickables = {
            row - self.viewport.top: target
            for row, target in clickables.items()
            if self.viewport.top <= row < self.viewport.top + self._viewport_height
        }
        while len(viewport) < self._viewport_height:
            viewport.append("")
        screen = [
            self._selection_line(
                line, self.viewport.top + index, self._viewport_width)
            for index, line in enumerate(viewport)
        ]
        if self.search.active and self.search.query:
            screen = [self.search.highlight(line) for line in screen]
        if with_scrollbar:
            screen = [
                line + self._scrollbar_cell(index)
                for index, line in enumerate(screen)
            ]
        screen.extend(fit_line(line, columns) for line in bottom)
        cursor_row = self._viewport_height + self._input_cursor_screen_row()
        cursor_column = min(
            columns,
            self._input_window.cursor_column
            if self.input_visible
            else self.input_cursor_column + _display_width(self._prompt_prefix()),
        )
        cursor = (
            f"\x1b[{max(1, cursor_row + 1)};{max(1, cursor_column + 1)}H"
            + (SHOW_CURSOR if self.input_visible else HIDE_CURSOR)
        )
        # 只重画变化的行：整屏 CLEAR + 全量重绘会让流式输出明显闪烁（pi 也做差量）。
        previous = None if force else self._painted_rows
        parts: list[str] = []
        if previous is None or len(previous) != len(screen):
            parts.append(CLEAR_SCREEN)
            parts.extend(
                f"{line}\x1b[K" + ("\r\n" if index < len(screen) - 1 else "")
                for index, line in enumerate(screen)
            )
        else:
            for index, line in enumerate(screen):
                if line == previous[index]:
                    continue
                parts.append(f"\x1b[{index + 1};1H{line}\x1b[K")
        self._painted_rows = list(screen)
        output = SYNC_BEGIN + "".join(parts) + cursor + SYNC_END
        if not parts and not force:
            # 画面没变：只把光标放回去，避免整帧重写
            output = SYNC_BEGIN + cursor + SYNC_END
        if force or output != self._last_render:
            self._last_render = output
            self._terminal_write(output)

    def _schedule_flush(self, delay: float) -> None:
        if self._flush_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            # 同步调用（测试、一次性渲染）：没有事件循环可等，立刻出帧。
            # 注意要**走差量**（不能 force），否则每帧整屏重绘 → 闪烁。
            self._render_pending()
            return
        self._flush_handle = loop.call_later(delay, self._on_flush_timer)

    def _on_flush_timer(self) -> None:
        self._flush_handle = None
        if self._frame_pending:
            self._render_pending()

    def _render_pending(self) -> None:
        """把待画帧落盘：绕过节流但仍走差量（force 会整屏重绘 → 闪烁）。"""
        self._frame_pending = False
        self._last_frame_at = 0.0
        self.render()

    def flush(self) -> None:
        """把被节流吞掉的那一帧画出来（流结束/工具边界/退出前必须调用）。"""
        if self._frame_pending:
            self._render_pending()

    # ---- 复制反馈 ---------------------------------------------------------
    def notice(self, text: str) -> None:
        """在输入区上方显示一行临时提示（不写进会话记录，不改状态栏）。"""
        self.notice_text = " ".join(str(text).split())
        self.render(force=True)

    def clear_notice(self) -> None:
        if self.notice_text:
            self.notice_text = ""
            self.render(force=True)

    def _selection_line(
        self,
        line: str,
        content_row: int,
        columns: int,
    ) -> str:
        points = self.selection.ordered()
        if points is None:
            return fit_line(line, columns)
        start, end = points
        if start.row <= content_row <= end.row:
            plain = strip_ansi(line)
            line_width = _display_width(plain)
            lo = start.column if content_row == start.row else 0
            hi = (
                min(end.column + 1, line_width)
                if content_row == end.row else line_width
            )
            if hi <= lo:
                return fit_line(line, columns)
            before, selected, after = split_ansi_columns(line, lo, hi)
            if strip_ansi(selected):
                # pi 语义：反显块内的颜色不丢，且每个 SGR 之后重新进入反显
                return fit_line(
                    before + apply_selection_highlight(selected) + after,
                    columns,
                )
        return fit_line(line, columns)

    def _prompt_prefix(self) -> str:
        return ""

    def _input_cursor_screen_row(self) -> int:
        return len(self.panels) + 1 + self._input_window.cursor_offset

    def _bottom_lines(self, columns: int) -> list[str]:
        rows = shutil.get_terminal_size((80, 24)).lines
        panels = self.panels
        if self.search.active:
            panels = (*panels, self.search.bar(columns))
        elif self.notice_text:
            panels = (*panels, self.notice_text)
        dock = BottomDock(
            panels=PanelDock(panels),
            input=InputDock(
                text=self.input_text,
                cursor_row=self.input_cursor_row,
                cursor_column=self.input_cursor_column,
                status=Status(self.status),
                suggestions=self.suggestions,
                color=self._color,
                visible=self.input_visible,
            ),
        )
        bottom = dock.render(columns, rows)
        self._input_window = dock.input.window
        return bottom

