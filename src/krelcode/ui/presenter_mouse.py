"""Transcript mouse routing for the fullscreen presenter.

拆出原因：presenter 已接近单文件体积上限；这段只做"屏幕坐标 → 会话区命中"，
与呈现状态机无关。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, cast

from .alt_screen import AltScreenSurface
from .tui.mouse import MouseEvent

if TYPE_CHECKING:
    from .prompt_writer import PromptWriter
    from .tui.controller import PanelController
    from .render import StreamRenderer

__all__ = ["TranscriptMouseMixin"]


class TranscriptMouseMixin:
    """Click/drag routing for the transcript area (fullscreen and native).

    宿主（``TerminalPresenter``）必须提供：``alt_screen``、``panel_controller``、
    ``renderer``、``prompt``、``prompt_text``、``_output_row_sequence``、
    ``_thinking_click_anchor``、``_tool_click_anchors``。
    """

    alt_screen: Optional[AltScreenSurface]
    renderer: "StreamRenderer"
    panel_controller: "PanelController"
    prompt: "PromptWriter"

    @property
    def prompt_text(self) -> str:  # 由宿主实现
        raise NotImplementedError
    _output_row_sequence: int
    _thinking_click_anchor: Optional[int]
    _tool_click_anchors: dict[int, int]

    def handle_transcript_mouse(self, event: MouseEvent) -> bool:
        alt_screen = cast(
            Optional[AltScreenSurface],
            getattr(self, "alt_screen", None),
        )
        if alt_screen is not None:
            return alt_screen.handle_mouse(event)
        if not event.is_left_click:
            return False
        origin = self.panel_controller.cursor_origin_row
        if origin is None:
            return False
        clicked_row = event.y - 1
        if clicked_row >= origin:
            return False
        distance = origin - clicked_row
        thinking_anchor = getattr(self, "_thinking_click_anchor", None)
        if thinking_anchor is not None:
            expected = self._output_row_sequence - thinking_anchor + 1
            if distance == expected:
                self._thinking_click_anchor = None
                handled = self.renderer.expand_thinking()
                if handled:
                    self.prompt.resume_or_show(self.prompt_text)
                return handled
        for index, anchor in reversed(tuple(self._tool_click_anchors.items())):
            expected = self._output_row_sequence - anchor + 1
            if distance == expected:
                self._tool_click_anchors.clear()
                handled = self.renderer.expand_tool_output(str(index))
                if handled:
                    self.prompt.resume_or_show(self.prompt_text)
                return handled
        return False

