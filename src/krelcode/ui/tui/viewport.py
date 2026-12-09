"""A small scroll viewport: content, height, offset, and follow-end state."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Viewport:
    content: list[str] = field(default_factory=list)
    height: int = 1
    top: int = 0
    follow_end: bool = True

    def __post_init__(self) -> None:
        self.sync()

    @property
    def max_top(self) -> int:
        return max(0, len(self.content) - max(1, self.height))

    def set_content(self, content: list[str]) -> None:
        # 调用方传进来的已经是独立列表时直接持有，避免每帧 O(n) 拷贝
        self.content = content if content is not self.content else self.content
        self.sync()

    def set_height(self, height: int) -> None:
        self.height = max(1, height)
        self.sync()

    def sync(self) -> None:
        if self.follow_end:
            self.top = self.max_top
        else:
            self.top = max(0, min(self.top, self.max_top))

    def visible(self) -> list[str]:
        return self.content[self.top:self.top + max(1, self.height)]

    def scroll_by(self, lines: int) -> None:
        self.follow_end = False
        self.top = max(0, min(self.max_top, self.top + lines))
        if self.top >= self.max_top:
            self.follow_end = True

    def scroll_to_start(self) -> None:
        self.follow_end = False
        self.top = 0

    def scroll_to_end(self) -> None:
        self.follow_end = True
        self.top = self.max_top

    def scroll_to(self, row: int) -> None:
        """把指定内容行滚入视口（搜索/提示跳转用），不改变 follow_end 语义。"""
        target = max(0, min(self.max_top, int(row)))
        if self.follow_end and target >= self.max_top:
            self.scroll_to_end()
            return
        self.follow_end = False
        self.top = target


class ViewportFieldsMixin:
    """Expose the historical scroll fields backed by a Viewport."""

    viewport: Viewport

    @property
    def scroll_top(self) -> int:
        return self.viewport.top

    @scroll_top.setter
    def scroll_top(self, value: int) -> None:
        self.viewport.top = max(0, value)

    @property
    def follow_end(self) -> bool:
        return self.viewport.follow_end

    @follow_end.setter
    def follow_end(self, value: bool) -> None:
        self.viewport.follow_end = value

    @property
    def _viewport_height(self) -> int:
        return self.viewport.height

    @_viewport_height.setter
    def _viewport_height(self, value: int) -> None:
        self.viewport.set_height(value)


__all__ = ["Viewport", "ViewportFieldsMixin"]
