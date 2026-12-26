"""可折叠工具输出块（Tool output blocks）的展示状态与行映射。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

from .text import wrap_line

__all__ = ["ToolOutputBlock", "ToolViewMixin"]


@dataclass
class ToolOutputBlock:
    row: int
    end_row: int
    index: int
    collapsed_lines: tuple[str, ...]
    expanded_lines: tuple[str, ...]
    expanded: bool = False

    def render(self, width: int) -> list[str]:
        source = self.expanded_lines if self.expanded else self.collapsed_lines
        lines: list[str] = []
        for line in source:
            if width > 0:
                lines.extend(wrap_line(line, width))
            else:
                lines.append(line)
        return lines

    def invalidate(self) -> None:
        return None


class ToolViewMixin:
    """宿主（``AltScreenSurface``）提供转写区、缓存与渲染能力。"""

    transcript: list[str]
    _tool_blocks: dict[int, ToolOutputBlock]
    _clickables: dict[int, tuple[str, str]]
    follow_end: bool
    _pending: str
    _flush_pending: Callable[[], None]
    _touch_content: Callable[[], None]
    scroll_to_end: Callable[..., None]
    render: Callable[..., None]

    def add_tool_block(
        self,
        index: int,
        collapsed_lines: Sequence[str],
        expanded_lines: Sequence[str],
    ) -> None:
        if self._pending:
            self._flush_pending()
        collapsed = tuple(str(line) for line in collapsed_lines)
        expanded = tuple(str(line) for line in expanded_lines)
        start = len(self.transcript)
        self.transcript.extend(collapsed)
        self._tool_blocks[start] = ToolOutputBlock(
            row=start,
            end_row=max(start, len(self.transcript) - 1),
            index=int(index),
            collapsed_lines=collapsed,
            expanded_lines=expanded,
        )
        self._clickables[start] = ("tool", str(index))
        self._touch_content()
        if self.follow_end:
            self.scroll_to_end(render=False)
        self.render()

    def toggle_tool_output(self, selector: str) -> bool | None:
        text = str(selector or "").strip().lstrip("#")
        if text in ("", "last", "latest"):
            block = max(
                self._tool_blocks.values(),
                key=lambda item: item.index,
                default=None,
            )
        else:
            try:
                index = int(text)
            except ValueError:
                return None
            block = next(
                (item for item in self._tool_blocks.values()
                 if item.index == index),
                None,
            )
        if block is None:
            return None
        block.expanded = not block.expanded
        self._touch_content()
        if self.follow_end:
            self.scroll_to_end(render=False)
        self.render()
        return block.expanded

    def trim_tool_blocks(self, limit: int) -> None:
        self._tool_blocks = {
            row: block for row, block in self._tool_blocks.items()
            if row < limit
        }
