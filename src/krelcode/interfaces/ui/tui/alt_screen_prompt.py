"""PromptWriter-compatible facade backed by :class:`AltScreenSurface`.

拆出原因：surface 已经承担视口/选择/搜索/滚动条，再把输入框 facade 放一起会
顶穿单文件体积上限。facade 只做"把输入状态翻译成 surface 调用"。
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, Optional

from ..input_view import InputClickMixin
from ..prompt_writer import PromptWriter
from ..prompt_writer import _display_width
from ..role_style import ROLE_USER
from .graphemes import strip_ansi
from .text import hanging_indent

if TYPE_CHECKING:
    from ..alt_screen import AltScreenSurface

__all__ = ["AltScreenPrompt"]


class AltScreenPrompt(InputClickMixin, PromptWriter):
    """PromptWriter-compatible facade backed by :class:`AltScreenSurface`."""

    surface: AltScreenSurface

    def __init__(self, surface: AltScreenSurface, *, color: bool) -> None:
        super().__init__(enabled=False, color=color)
        self.surface = surface
        self._alt_text = ""
        self._alt_visible = False

    @property
    def cursor_row_relative(self) -> int:
        return self.surface._input_cursor_screen_row()

    @property
    def rendered_rows(self) -> int:
        return len(self.surface._bottom_lines(shutil.get_terminal_size((80, 24)).columns))

    @property
    def input_indent(self) -> int:
        return hanging_indent(
            strip_ansi(self._alt_text).split("\n", 1)[0])

    def show(self, text: str) -> None:
        self._alt_text = text
        self._alt_visible = True
        self.surface.set_input(
            text,
            cursor_row=max(0, len(text.split("\n")) - 1),
            cursor_column=_display_width(text.split("\n")[-1]),
            visible=True,
        )

    def update(
        self,
        text: str,
        suggestions: Optional[list[str]] = None,
        *,
        cursor_row: Optional[int] = None,
        cursor_column: Optional[int] = None,
    ) -> None:
        self._alt_text = text
        self._alt_visible = True
        lines = text.split("\n")
        row = len(lines) - 1 if cursor_row is None else cursor_row
        column = (
            _display_width(lines[row])
            if cursor_column is None else cursor_column
        )
        self.surface.set_input(
            text,
            tuple(suggestions or ()),
            cursor_row=row,
            cursor_column=column,
            visible=True,
        )

    def set_panels(self, lines: list[str] | tuple[str, ...], *, redraw: bool = True) -> None:
        self.surface.set_panels(lines)

    def set_status(self, status: str) -> None:
        self.surface.set_status(status)

    def suspend(self) -> None:
        self._alt_visible = False
        self.surface.hide_input()

    def hide(self) -> None:
        self.suspend()

    def resume_or_show(self, fallback: str) -> None:
        if not self._alt_visible:
            text = self._alt_text or fallback
            self.show(text)

    def retarget_prompt(self, old: str, new: str) -> None:
        if self._alt_text.startswith(old):
            self._alt_text = new + self._alt_text[len(old):]
            if self._alt_visible:
                self.show(self._alt_text)

    def submitted(self, *, raw: bool = True) -> None:
        submitted = self._alt_text.rstrip()
        self._alt_text = ""
        # Clear/hide the dock before writing the user line so a throttled frame
        # cannot paint both the transcript line and the stale submitted draft.
        self.hide()
        if raw and submitted:
            self.surface.set_transcript_role(ROLE_USER)
            self.surface.write_transcript(submitted + "\n")
            self.surface.set_transcript_role("")
            self.surface.mark_prompt()

    def finish(self) -> None:
        self.hide()

__all__ = ["AltScreenPrompt"]
