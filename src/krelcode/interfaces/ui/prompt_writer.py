"""Prompt rendering and display-width primitives.

This module owns only ANSI-safe drawing primitives.  The raw interactive line
editor composes them in :mod:`repl_primitives`.
"""

from __future__ import annotations

import shutil
import sys
import threading

from functools import lru_cache
from typing import Callable, Optional, TypeAlias

from .render import DIM, RESET, auto_color
from .role_style import ROLE_USER, paint_role_line
from .tui.editor_layout import layout_text
from .tui.graphemes import (
    display_width,
    grapheme_width,
    render_cursor,
    strip_ansi,
    truncate_columns,
)
from .tui.text import hanging_indent

IDLE_PROMPT = "❯ "
RUNNING_PROMPT = "↳ "
MENU_ROWS = 5

PromptRenderState: TypeAlias = tuple[str, tuple[str, ...], int, int]


def _stdout_write(s: str) -> None:
    sys.stdout.write(s)
    sys.stdout.flush()


def _char_width(ch: str) -> int:
    """Compatibility helper; terminal width is defined per grapheme."""
    return grapheme_width(ch)


@lru_cache(maxsize=8192)
def _display_width(text: str) -> int:
    """Terminal display width through the shared grapheme-aware layer."""
    return display_width(text)


def _truncate_display(text: str, width: int) -> str:
    return truncate_columns(text, width)


def _pad_display(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _input_rule(color: bool = False) -> str:
    """pi 风格输入区上边界；留 1 列避免终端自动换行产生空行。"""
    columns = shutil.get_terminal_size((80, 24)).columns
    rule = "─" * max(1, columns - 1)
    return f"{DIM}{rule}{RESET}" if color else rule


class PromptWriter:
    """多行输入框渲染器；每次从顶边界整体重绘，保证光标和菜单一致。"""

    CLEAR_LINE = "\r\x1b[2K"
    CLEAR_BELOW = "\x1b[0J"
    CURSOR_UP = "\x1b[1A"
    CURSOR_DOWN = "\x1b[1B"
    SAVE_CURSOR = "\x1b[s"
    RESTORE_CURSOR = "\x1b[u"

    def __init__(self, write: Optional[Callable[[str], None]] = None,
                 enabled: Optional[bool] = None,
                 color: Optional[bool] = None,
                 *, cursor_probe: bool = False) -> None:
        self._write = write or _stdout_write
        self.enabled = sys.stdout.isatty() if enabled is None else enabled
        self._color = auto_color() if color is None else color
        self._visible = False
        self._last: Optional[PromptRenderState] = None
        self._prompt_width = 0
        self._suggestions: tuple[str, ...] = ()
        self._input_rows = 1
        self._menu_rows = 0
        self._rendered_rows = 0
        self._cursor_row = 0
        self._submitted = False
        self._submitted_offset = 0
        self._status = ""
        self._last_status = ""
        self._panel_lines: tuple[str, ...] = ()
        self._cursor_probe = cursor_probe
        self._lock = threading.RLock()

    @property
    def _rule(self) -> str:
        """当前终端宽度下的输入区边界，供渲染诊断与测试使用。"""
        return _input_rule(self._color)

    def show(self, text: str) -> None:
        with self._lock:
            if not self.enabled:
                return
            if self._visible:
                if (self._last is not None and self._last[0] == text
                        and not self._last[1]
                        and self._last_status == self._status):
                    self._submitted = False
                    return
                self.hide()
            row, column = self._end_position(text)
            self._render(text, [], cursor_row=row, cursor_column=column)
            self._submitted = False

    def update(
        self,
        text: str,
        suggestions: Optional[list[str]] = None,
        *,
        cursor_row: Optional[int] = None,
        cursor_column: Optional[int] = None,
    ) -> None:
        """重绘任意多行输入；cursor_row 以输入正文第一行为 0。"""
        with self._lock:
            if not self.enabled or not self._visible:
                return
            lines = text.split("\n")
            row = (len(lines) - 1 if cursor_row is None
                   else max(0, min(cursor_row, len(lines) - 1)))
            column = (_display_width(lines[row]) if cursor_column is None
                      else max(0, cursor_column))
            signature = (text, tuple(suggestions or ()), row, column,
                         self._status)
            if self._last is not None and signature == (
                    *self._last, self._last_status):
                return
            self._render(text, suggestions or [], row, column)

    def set_panels(self, lines: list[str] | tuple[str, ...],
                   *, redraw: bool = True) -> None:
        """Update the fixed-height panel dock above the input editor."""
        with self._lock:
            normalized = tuple(lines)
            if normalized == self._panel_lines:
                return
            self._panel_lines = normalized
            if (not redraw or not self.enabled or not self._visible
                    or self._last is None):
                return
            text, suggestions, row, column = self._last
            self._render(text, list(suggestions), row, column)

    def set_cursor_probe(self, enabled: bool) -> None:
        self._cursor_probe = bool(enabled)

    @property
    def cursor_row_relative(self) -> int:
        return self._cursor_row

    @property
    def input_indent(self) -> int:
        text = self._last[0] if self._last is not None else ""
        return hanging_indent(
            strip_ansi(text).split("\n", 1)[0])

    @property
    def rendered_rows(self) -> int:
        return self._rendered_rows

    def set_status(self, status: str) -> None:
        """更新输入框下方的单行状态；可见时原地重绘且保留草稿。"""
        with self._lock:
            # 保留内部空格：右侧块靠空格右对齐
            status = str(status or "").rstrip()
            if status == self._status:
                return
            had_status = bool(self._status)
            self._status = status
            if not self.enabled or not self._visible or self._last is None:
                return
            if had_status and status:
                self._update_status_in_place()
                self._last_status = status
                return
            text, suggestions, row, column = self._last
            self._render(text, list(suggestions), row, column)

    def suspend(self) -> None:
        """临时让出终端输出区，但保留可见草稿以便 ``resume``。"""
        with self._lock:
            if not self.enabled or not self._visible:
                return
            self._move_to_top()
            self._write(self.CLEAR_BELOW)
            self._visible = False

    def resume_or_show(self, fallback: str) -> None:
        """恢复 suspend 前草稿；没有草稿时显示 fallback 提示符。"""
        with self._lock:
            if not self.enabled or self._visible:
                return
            if self._last is not None:
                text, suggestions, row, column = self._last
                self._render(text, list(suggestions), row, column)
            else:
                self.show(fallback)

    def retarget_prompt(self, old: str, new: str) -> None:
        """切换运行/空闲提示符，同时保留用户已经输入的草稿。"""
        with self._lock:
            if not self.enabled or self._last is None:
                return
            text, suggestions, row, column = self._last
            if not text.startswith(old):
                return
            self._last = (
                new + text[len(old):], suggestions, row, column)
            if self._visible:
                text, suggestions, row, column = self._last
                self._render(text, list(suggestions), row, column)

    @staticmethod
    def _end_position(text: str) -> tuple[int, int]:
        lines = text.split("\n")
        return len(lines) - 1, _display_width(lines[-1])

    def _block(
        self, text: str, suggestions: list[str], *,
        submitted: bool = False,
    ) -> list[str]:
        rule = _input_rule(self._color)
        input_lines = text.split("\n")
        if self._color and submitted:
            width = max(
                1, shutil.get_terminal_size((80, 24)).columns - 1)
            input_lines = [
                paint_role_line(
                    line, ROLE_USER, color=True, width=width)
                for line in input_lines
            ]
        status_rows: list[str] = []
        if self._status:
            status_rows.append(self._status_line())
        menu = list(suggestions[:MENU_ROWS])
        self._input_rows = len(input_lines)
        self._menu_rows = len(menu)
        return [*self._panel_lines, rule, *input_lines, rule, *menu, *status_rows]

    def _status_line(self) -> str:
        columns = shutil.get_terminal_size((80, 24)).columns
        status = _truncate_display(
            f"  {self._status}", max(1, columns - 1))
        return f"{DIM}{status}{RESET}" if self._color else status

    def _update_status_in_place(self) -> None:
        """Refresh only the status row, leaving panel and input borders intact."""
        status_row = (
            len(self._panel_lines) + self._input_rows + self._menu_rows + 2)
        distance = status_row - self._cursor_row
        cursor_column = self._prompt_width
        self._write("\r")
        if distance > 0:
            self._write(self.CURSOR_DOWN * distance)
        elif distance < 0:
            self._write(self.CURSOR_UP * -distance)
        self._write(self.CLEAR_LINE)
        self._write(self._status_line())
        self._write("\r")
        if distance > 0:
            self._write(self.CURSOR_UP * distance)
        elif distance < 0:
            self._write(self.CURSOR_DOWN * -distance)
        self._write("\r")
        if cursor_column > 0:
            self._write(f"\x1b[{cursor_column}C")

    def _move_to_top(self) -> None:
        if self._cursor_row > 0:
            self._write("\r" + self.CURSOR_UP * self._cursor_row)
        else:
            self._write("\r")

    def _render(
        self,
        text: str,
        suggestions: list[str],
        cursor_row: int,
        cursor_column: int,
        *,
        submitted: bool = False,
    ) -> None:
        columns = shutil.get_terminal_size((80, 24)).columns
        plain_text = strip_ansi(text)
        visual = layout_text(
            plain_text,
            cursor_row,
            cursor_column,
            width=max(1, columns - 1),
            continuation_indent=hanging_indent(
                plain_text.split("\n", 1)[0]),
        )
        visual_text = "\n".join(row.text for row in visual.rows)
        visual_cursor_row = visual.cursor_row
        visual_cursor_column = visual.cursor_column
        if self._visible:
            self._move_to_top()
            self._write(self.CLEAR_BELOW)
        rows = self._block(
            visual_text, suggestions, submitted=submitted)
        input_start = len(self._panel_lines) + 1
        input_index = input_start + min(
            visual_cursor_row, self._input_rows - 1)
        rows[input_index] = render_cursor(
            rows[input_index], visual_cursor_column)
        self._write("\n".join(rows))
        self._rendered_rows = len(rows)
        target_row = len(self._panel_lines) + 1 + visual_cursor_row
        moves_up = self._rendered_rows - 1 - target_row
        self._write("\r")
        if moves_up > 0:
            self._write(self.CURSOR_UP * moves_up)
        if visual_cursor_column > 0:
            self._write(f"\x1b[{visual_cursor_column}C")
        if self._cursor_probe and self.enabled:
            self._write("\x1b[6n")
        self._visible = True
        self._cursor_row = target_row
        self._prompt_width = visual_cursor_column
        self._suggestions = tuple(suggestions[:MENU_ROWS])
        self._last = (text, tuple(suggestions), cursor_row, cursor_column)
        self._last_status = self._status
        if not submitted:
            # Any fresh render (typing, resume, status refresh) invalidates a
            # previous submit marker; otherwise finishing later would jump to a
            # stale ESC[s position and leave the current prompt box on screen.
            self._submitted = False
            self._submitted_offset = 0

    def submitted(self, *, raw: bool = True) -> None:
        """Keep the submitted input, clear the menu, and return to its end."""
        with self._lock:
            was_visible = self.enabled and self._visible
            if was_visible:
                if self._color and self._last is not None:
                    text, suggestions, row, column = self._last
                    self._render(
                        text, list(suggestions), row, column,
                        submitted=True)
                self._move_to_top()
                self._write(self.SAVE_CURSOR)
                self._write("\r")
                after_content = (
                    len(self._panel_lines)
                    + self._input_rows
                    + self._menu_rows
                    + 2
                    + (1 if self._status else 0)
                )
                self._write(self.CURSOR_DOWN * after_content)
                self._write(self.CLEAR_BELOW)
            self._visible = False
            self._last = None
            self._last_status = ""
            self._submitted = was_visible
            self._submitted_offset = after_content if was_visible else 0

    def hide(self) -> None:
        with self._lock:
            if not self.enabled or not self._visible:
                return
            self._move_to_top()
            self._write(self.CLEAR_BELOW)
            self._visible = False
            self._last = None
            self._last_status = ""
            self._cursor_row = 0
            self._submitted = False
            self._submitted_offset = 0

    def _hard_clear(self, lines: int = 5) -> None:
        # 终端对 ESC[s/u 支持不一；退出时再向上清固定行数兜底，
        # 确保 /exit、状态行和输入框都不留在 shell 里。
        self._write(self.CLEAR_LINE + (
            self.CURSOR_UP + self.CLEAR_LINE) * max(1, lines) + "\r")

    def _atexit_clear(self) -> None:
        try:
            self._hard_clear()
        except Exception:
            return

    def clear_current_line(self) -> None:
        with self._lock:
            if self.enabled:
                self._write(self.CLEAR_LINE)

    def finish(self) -> None:
        """退出前结束当前终端行；已提交的输入（如 /exit）不留在屏幕上。"""
        with self._lock:
            if not self.enabled:
                return
            if self._visible:
                self.hide()
            if self._submitted:
                # submitted() 保存了输入块左上角；恢复后整块清除，
                # 避免状态行/多行输入/menu 改变行数时偏移计算失准。
                self._write(self.RESTORE_CURSOR + "\r" + self.CLEAR_BELOW)
            else:
                self._write(self.CLEAR_LINE + "\r\n")
            self._submitted = False
            self._submitted_offset = 0


__all__ = [
    "IDLE_PROMPT",
    "MENU_ROWS",
    "PromptRenderState",
    "PromptWriter",
    "RUNNING_PROMPT",
    "_display_width",
    "_input_rule",
    "_pad_display",
    "_stdout_write",
    "_truncate_display",
]
