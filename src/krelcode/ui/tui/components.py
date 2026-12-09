"""Small component model for the fullscreen transcript.

Components return terminal lines from ``render(width)``.  This mirrors pi's
tree-shaped TUI without coupling rendering to terminal IO.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, Sequence

from ..render import DIM, RESET
from ..terminal_markdown import render_markdown
from .text import wrap_line


class Component(Protocol):
    def render(self, width: int) -> list[str]: ...
    def invalidate(self) -> None: ...


@dataclass
class Text:
    lines: tuple[str, ...] = ()

    def render(self, width: int) -> list[str]:
        return list(self.lines)

    def invalidate(self) -> None:
        return None


@dataclass
class Container:
    children: list[Component] = field(default_factory=list)

    def add(self, child: Component) -> None:
        self.children.append(child)

    def clear(self) -> None:
        self.children.clear()

    def render(self, width: int) -> list[str]:
        lines: list[str] = []
        for child in self.children:
            lines.extend(child.render(width))
        return lines

    def invalidate(self) -> None:
        for child in self.children:
            child.invalidate()


@dataclass
class Thinking:
    row: int
    content: str
    expanded: bool
    color: bool

    def render(self, width: int) -> list[str]:
        marker = "▼" if self.expanded else "▶"
        action = "点击折叠" if self.expanded else "点击展开"
        label = f"{marker} ✻ Thinking · {action}"
        if self.color:
            label = f"{DIM}{label}{RESET}"
        children: list[Component] = [Text((label,))]
        if self.expanded:
            rendered = render_markdown(self.content, self.color)
            children.append(Text(tuple(f"  {line}" for line in rendered.splitlines())))
        return Container(children).render(width)

    def invalidate(self) -> None:
        return None


class LineCache:
    """Per-row wrapped-line cache (identity-keyed on the source row string).

    A streaming delta re-renders the whole transcript today: wrapping every
    historical row through ANSI-aware width math on each token.  Rows are
    immutable strings that keep their identity as the transcript grows, so an
    identity check turns "render the whole history" into "render the tail".
    """

    def __init__(self) -> None:
        self._rows: dict[int, tuple[str, int, tuple[str, ...]]] = {}
        self.hits = 0
        self.misses = 0

    def wrap(self, row: int, raw: str, width: int) -> tuple[str, ...]:
        cached = self._rows.get(row)
        if cached is not None and cached[0] is raw and cached[1] == width:
            self.hits += 1
            return cached[2]
        self.misses += 1
        wrapped = tuple(wrap_line(raw, width)) if width > 0 else (raw,)
        self._rows[row] = (raw, width, wrapped)
        return wrapped

    def prune(self, size: int) -> None:
        if len(self._rows) <= size:
            return
        for row in [row for row in self._rows if row >= size]:
            del self._rows[row]

    def clear(self) -> None:
        self._rows.clear()


@dataclass
class Transcript:
    """A transcript is a sequence of wrapped text rows plus thinking blocks."""

    rows: Sequence[str]
    thinking: dict[int, Thinking]
    clickables: dict[int, tuple[str, str]]
    lines: LineCache | None = None

    def render(self, width: int) -> tuple[list[str], dict[int, tuple[str, str]]]:
        lines: list[str] = []
        clicks: dict[int, tuple[str, str]] = {}
        for row, line in enumerate(self.rows):
            block = self.thinking.get(row)
            if block is not None:
                start = len(lines)
                lines.extend(block.render(width))
                clicks[start] = ("thinking", str(row))
                continue
            start = len(lines)
            if self.lines is not None:
                lines.extend(self.lines.wrap(row, line, width))
            elif width > 0:
                lines.extend(wrap_line(line, width))
            else:
                lines.append(line)
            target = self.clickables.get(row)
            if target is not None:
                clicks[start] = target
        return lines, clicks

    def invalidate(self) -> None:
        return None


__all__ = [
    "Component",
    "Container",
    "LineCache",
    "Text",
    "Thinking",
    "Transcript",
]
