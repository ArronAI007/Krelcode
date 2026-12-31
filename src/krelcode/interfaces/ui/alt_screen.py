"""Application-owned fullscreen terminal backend.

The native terminal mode leaves scrollback, selection, and text copying to the
terminal emulator.  This backend instead owns a bounded viewport, transcript,
selection state, wheel handling, and clipboard writes while keeping the REPL
editor as the input authority.
"""

from __future__ import annotations

import asyncio
import io
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, TextIO

from .prompt_writer import PromptWriter, _display_width
from .clipboard_copy import SelectionClipboardMixin
from .input_view import InputClickMixin, InputWindow
from .tui.dock import BottomDock, InputDock, PanelDock, Status
from .render import DIM, RESET, auto_color
from .role_style import BlockGapTracker, cap_exit_transcript, format_exit_transcript, has_visible_content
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
from .tui.selection_autoscroll import SelectionAutoScrollMixin
from .tui.thinking_view import ThinkingBlock, ThinkingViewMixin
from .tui.tool_view import ToolOutputBlock, ToolViewMixin
from .tui.text import (
    apply_selection_highlight,
    split_ansi_columns,
    fit_line,
    strip_ansi,
    visible_width,
    wrap_line,
)
from .tui.terminal_caps import TerminalCapabilities, get_capabilities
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

class AltScreenSurface(
    SelectionClipboardMixin, SelectionAutoScrollMixin,
    ToolViewMixin, ThinkingViewMixin, ViewportFieldsMixin,
):
    """Fullscreen viewport with application-owned scrolling and selection."""

    # 退出回填上限：保留用户问题/思考等头部与最终答案尾部，避免截断成半段。
    FINAL_DUMP_MAX_LINES = 2000
    def __init__(
        self,
        *,
        write: Optional[Callable[[str], None]] = None,
        clipboard: Optional[Callable[[str], bool]] = None,
        color: Optional[bool] = None,
        scrollbar: str = "auto",
        exit_output: str = "transcript",
        show_thinking: bool = False,
        terminal_capabilities: Optional[TerminalCapabilities] = None,
    ) -> None:
        self._terminal_stream = sys.stdout
        self._terminal_write = write or self._write_terminal
        self._clipboard = clipboard or self._system_clipboard
        self._clipboard_init()
        self._color = auto_color() if color is None else color
        self.capabilities = (
            get_capabilities()
            if terminal_capabilities is None else terminal_capabilities
        )
        self._active = False
        self._render_lock = threading.RLock()
        self._old_stdout: Optional[TextIO] = None
        self._proxy = _TranscriptWriter(self)
        self.transcript: list[str] = []
        # 启动横幅所在的行号：退出回填时跳过（见 write_transcript/stop）
        self._header_rows: set[int] = set()
        self._pending = ""
        self._pending_role = ""
        self._write_role = ""
        self._row_roles: dict[int, str] = {}
        self._block_gaps = BlockGapTracker()
        self.viewport = Viewport()
        self._viewport_width = 1
        self._clickables: dict[int, tuple[str, str]] = {}
        self._thinking_blocks: dict[int, ThinkingBlock] = {}
        self._tool_blocks: dict[int, ToolOutputBlock] = {}
        self._thinking_turn_text = ""
        self._latest_thinking_row: Optional[int] = None
        self._thinking_segment_active = False
        self._visible_clickables: dict[int, tuple[str, str]] = {}
        self._on_click: Optional[Callable[[str, str], bool]] = None
        self.selection = SelectionController()
        self.mouse = MouseController(self.selection)
        self._selection_autoscroll_init()
        self._last_render = ""
        #: 上一帧真正画到屏幕上的行（差量重绘用；None 表示还没画过）
        self._painted_rows: Optional[list[str]] = None
        #: 上一帧的列宽；变化时整屏重画（缩窗后旧行宽全部失效）
        self._last_columns = 0
        #: 内容渲染缓存：滚动与重绘都不必整段重渲染
        self._content_revision = 0
        self._content_cache: Optional[
            tuple[int, int, list[str], dict[int, tuple[str, str]]]] = None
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

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> None:
        if self._active:
            return
        self._active = True
        try:
            self._clipboard_bind_loop(asyncio.get_running_loop())
        except RuntimeError:
            self._clipboard_loop = None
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
        self._stop_selection_autoscroll()
        handle = self._flush_handle
        if handle is not None:
            cancel = getattr(handle, "cancel", None)
            if callable(cancel):
                cancel()
            self._flush_handle = None
        self._flush_pending()
        self.flush_clipboard(timeout=0.25)
        final = format_exit_transcript(
            self.transcript, header_rows=self._header_rows,
            thinking_rows=self._thinking_blocks,
            row_roles=self._row_roles)
        final = cap_exit_transcript(
            final, max_lines=self.FINAL_DUMP_MAX_LINES)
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
        """滚动用的内容行：走同一份缓存（不再整段重渲染）。"""
        lines, _clicks = self._render_content(self._viewport_width)
        return lines

    def _touch_content(self) -> None:
        """内容变了：让渲染缓存失效（滚动时才能 O(可视行)）。"""
        self._content_revision += 1

    def set_transcript_role(self, role: str) -> None:
        self._write_role = str(role or "")
        self._block_gaps.set_role(self._write_role)

    def _insert_block_gap(self) -> None:
        if self._pending: self._flush_pending()
        if self.transcript and self.transcript[-1] != "":
            self.transcript.append("")
            self._touch_content()

    def _render_content(
        self,
        columns: int = 0,
    ) -> tuple[list[str], dict[int, tuple[str, str]]]:
        cached = self._content_cache
        if (
            cached is not None
            and cached[0] == self._content_revision
            and cached[1] == columns
        ):
            return cached[2], cached[3]
        source = (
            [*self.transcript, self._pending]
            if self._pending else list(self.transcript)
        )
        thinking = {
            row: Thinking(row, block.content, block.expanded, self._color)
            for row, block in self._thinking_blocks.items()
        }
        roles = self._row_roles
        if self._pending and self._pending_role:
            roles = {**roles, len(self.transcript): self._pending_role}
        self._line_cache.prune(len(source))
        lines, clicks = Transcript(
            source, thinking, self._clickables, lines=self._line_cache,
            roles=roles, color=self._color, tools=self._tool_blocks,
        ).render(columns)
        self._content_cache = (
            self._content_revision, columns, lines, clicks)
        return lines, clicks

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

    def _mark_current(self, kind: str, value: str) -> None:
        if self._pending:
            self._flush_pending()
        row = len(self.transcript) - 1
        if row >= 0:
            self._clickables[row] = (kind, value)
            self._touch_content()   # clickables 参与内容渲染（缓存必须失效）
            self.render()

    def write_transcript(self, text: str, *, header: bool = False) -> None:
        """Append output; ``header=True`` marks startup chrome (the banner).

        Header rows are rendered like everything else but excluded from the
        final screen dump on exit: `stop(print_final=True)` restores the
        conversation to the terminal, and re-printing the logo there is noise.
        """
        if not text:
            return
        if (self._write_role and has_visible_content(text)
                and self._block_gaps.consume()): self._insert_block_gap()
        before_rows = len(self.transcript)
        remaining = text
        while remaining:
            match = _REWRITE_RE.search(remaining)
            if match is not None:
                before = remaining[:match.start()]
                self._append_fragment(before, commit=False)
                self._pending = ""
                self._pending_role = ""
                remaining = remaining[match.end():]
                continue
            if "\r" in remaining and "\n" not in remaining:
                parts = remaining.split("\r")
                self._pending = parts[-1]
                self._pending_role = self._write_role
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

    def begin_stream_reconcile(self) -> int:
        """Record a stable transcript anchor before an assistant segment."""
        if self._pending:
            self._flush_pending()
        return len(self.transcript)

    def replace_streamed_since(self, anchor: int, rendered: str) -> None:
        """Replace the last streamed assistant segment with final text."""
        if anchor < 0 or anchor > len(self.transcript):
            return
        leading_spacer = anchor < len(self.transcript) and self.transcript[anchor] == ""
        self._pending = ""
        self._pending_role = ""
        del self.transcript[anchor:]
        self._row_roles = {
            row: role for row, role in self._row_roles.items()
            if row < anchor
        }
        self._clickables = {
            row: target
            for row, target in self._clickables.items()
            if row < anchor
        }
        self._thinking_blocks = {
            row: block for row, block in self._thinking_blocks.items()
            if row < anchor
        }
        self.trim_tool_blocks(anchor)
        self._header_rows = {
            row for row in self._header_rows if row < anchor
        }
        self._prompt_rows = [
            row for row in self._prompt_rows if row < anchor
        ]
        self._latest_thinking_row = next(reversed(self._thinking_blocks), None)
        if leading_spacer: self.transcript.append("")
        self._touch_content()
        if rendered:
            self.write_transcript(rendered)
        else:
            self.render()
        self.flush()

    def _append_fragment(self, text: str, *, commit: bool) -> None:
        if not commit:
            if not self._pending:
                self._pending_role = self._write_role
            self._pending += text
            return
        combined = self._pending + text
        role = self._pending_role if self._pending else self._write_role
        parts = combined.split("\n")
        self._pending = parts.pop() if parts else ""
        for index, part in enumerate(parts):
            row = len(self.transcript)
            self.transcript.append(part)
            part_role = role if index == 0 else self._write_role
            if part_role:
                self._row_roles[row] = part_role
        self._pending_role = self._write_role if self._pending else ""
        self._touch_content()

    def _flush_pending(self) -> None:
        if self._pending:
            row = len(self.transcript)
            self.transcript.append(self._pending)
            if self._pending_role:
                self._row_roles[row] = self._pending_role
            self._pending = ""
            self._pending_role = ""
            self._touch_content()

    def set_panels(self, lines: tuple[str, ...] | list[str]) -> None:
        self.panels = tuple(lines)
        self.render()

    def set_status(self, status: str) -> None:
        # 保留内部空格：右侧块靠空格右对齐（不要 collapse）
        self.status = str(status or "").rstrip()
        self.render()

    def set_input(
        self,
        text: str,
        suggestions: tuple[str, ...] = (),
        *,
        cursor_row: int = 0,
        cursor_column: Optional[int] = None,
        visible: bool = True,
    ) -> None:
        # 用户开始输入后：临时的复制提示消失，选区高亮也清掉
        self._stop_selection_autoscroll()
        self.notice_text = ""
        self.selection.clear()
        self.input_text = text
        self.suggestions = suggestions
        lines = text.split("\n")
        self.input_cursor_row = max(0, min(cursor_row, len(lines) - 1))
        if cursor_column is None:
            cursor_column = _display_width(lines[self.input_cursor_row])
        self.input_cursor_column = max(0, cursor_column)
        self.input_visible = visible
        self.input_rows = max(1, len(text.split("\n")))
        self.render_immediate()

    def hide_input(self) -> None:
        self.input_visible = False
        self.input_text = ""
        self.render()

    def scroll_by(self, lines: int) -> None:
        self._stop_selection_autoscroll()
        self.selection.clear()
        before = self.viewport.top
        # 内容由 render() 同步；这里只移视口，滚动是 O(可视行)
        self.viewport.scroll_by(lines)
        self.render(force=self.viewport.top != before)

    def scroll_to_end(self, *, render: bool = True) -> None:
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
            self.render(force=True)
            return True
        if key == "end":
            self.viewport.scroll_to_end()
            self.render(force=True)
            return True
        return False

    def handle_mouse(self, event: MouseEvent) -> bool:
        return self.mouse.handle(
            event,
            viewport_height=self._viewport_height,
            point=self._point_for_event,
            line_text=self._selection_source_line,
            is_clickable=self._is_clickable_point,
            scroll=self.scroll_by,
            auto_scroll=self._update_selection_autoscroll,
            stop_auto_scroll=self._stop_selection_autoscroll,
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

    def _selection_source_line(self, row: int) -> str:
        content, _clicks = self._render_content(self._viewport_width)
        return content[row] if 0 <= row < len(content) else ""

    def _is_clickable_point(self, point: SelectionPoint) -> bool:
        screen_row = point.row - self.viewport.top
        return screen_row in self._visible_clickables

    def _activate_click(self, event: MouseEvent) -> None:
        screen_row = max(0, min(
            self._viewport_height - 1, event.y - 1))
        target = self._visible_clickables.get(screen_row)
        if target and self._on_click is not None:
            self._on_click(target[0], target[1])

    #: 流式帧率上限（pi 用合并渲染请求达到同样效果）。未 force 的渲染在这个
    #: 窗口内只记一个"待画"标记，由下一帧或 flush() 落盘。
    FRAME_INTERVAL_SECONDS = 1 / 60

    def render(self, *, force: bool = False) -> None:
        with self._render_lock:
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
            if columns != self._last_columns:
                # 终端改列宽后旧帧的行宽都失效：强制整屏重画，避免残留错位
                self._last_columns = columns
                self._painted_rows = []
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
            sync_begin = SYNC_BEGIN if self.capabilities.synchronized_output else ""
            sync_end = SYNC_END if self.capabilities.synchronized_output else ""
            output = sync_begin + "".join(parts) + cursor + sync_end
            if not parts and not force:
                # 画面没变：只把光标放回去，避免整帧重写
                output = sync_begin + cursor + sync_end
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

    def render_immediate(self) -> None:
        """Render latency-sensitive input without forcing a full redraw."""
        handle = self._flush_handle
        if handle is not None:
            cancel = getattr(handle, "cancel", None)
            if callable(cancel):
                cancel()
            self._flush_handle = None
        self._last_frame_at = 0.0
        self._frame_pending = False
        self.render()

    # ---- 复制反馈 ---------------------------------------------------------
    def notice(self, text: str) -> None:
        """在输入区上方显示一行临时提示（不写进会话记录，不改状态栏）。"""
        self.notice_text = " ".join(str(text).split())
        self.render_immediate()

    def clear_notice(self) -> None:
        if self.notice_text:
            self.notice_text = ""
            self.render_immediate()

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
        # 输入框永远在 dock 最下方：位置由 dock 算好（top_index 是首行输入）
        return self._input_window.top_index + self._input_window.cursor_offset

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
