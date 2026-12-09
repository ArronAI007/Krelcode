"""推理块（Thinking）的折叠状态与行映射。

拆出原因：``ui/alt_screen.py`` 已到单文件体积上限；这部分只依赖会话行、
待画文本和渲染回调，是独立的展示状态机。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from ..terminal_markdown import render_markdown

__all__ = ["ThinkingBlock", "ThinkingViewMixin"]


@dataclass
class ThinkingBlock:
    row: int
    content: str
    #: 默认折叠（pi 的 hideThinkingBlock=true）；Ctrl+T / 点击 / /thinking 展开
    expanded: bool = False


class ThinkingViewMixin:
    """宿主（``AltScreenSurface``）提供下列状态与动作。

    这里只用**类型注解**、不写实现：注解不会生成属性，运行时仍由宿主与
    ``ViewportFieldsMixin`` 提供（否则会盖掉宿主的 property）。
    """

    transcript: list[str]
    _color: bool
    _pending: str
    _clickables: dict[int, tuple[str, str]]
    _thinking_blocks: dict[int, ThinkingBlock]
    _thinking_turn_text: str
    _latest_thinking_row: int | None
    _thinking_segment_active: bool
    show_thinking: bool
    follow_end: bool
    scroll_top: int
    _flush_pending: Callable[[], None]
    _touch_content: Callable[[], None]
    render: Callable[..., None]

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
        self._touch_content()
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
        self._touch_content()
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
        self._touch_content()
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

