"""Modal overlay and focus stack for the fullscreen TUI."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, Sequence

from ..diff_review import DiffPager


class Overlay(Protocol):
    id: str
    active: bool

    def render(self, width: int, height: int, *, color: bool = False) -> Sequence[str]: ...
    def handle_key(self, key: str) -> str: ...
    def close(self) -> None: ...


@dataclass
class DiffOverlay:
    pager: DiffPager
    id: str = "diff"
    active: bool = True

    def render(self, width: int, height: int, *, color: bool = False) -> Sequence[str]:
        return self.pager.render(width, height, color=color)

    def handle_key(self, key: str) -> str:
        return self.pager.handle_key(key)

    def close(self) -> None:
        self.active = False
        self.pager.close()


@dataclass
class TextOverlay:
    id: str
    lines: tuple[str, ...] = ()
    active: bool = True

    def render(self, width: int, height: int, *, color: bool = False) -> Sequence[str]:
        return self.lines[:max(1, height)]

    def handle_key(self, key: str) -> str:
        if key in {"escape", "q"}:
            self.close()
            return "close"
        return ""

    def close(self) -> None:
        self.active = False


@dataclass
class FocusStack:
    layers: list[str] = field(default_factory=lambda: ["editor"])

    @property
    def current(self) -> str:
        return self.layers[-1]

    def push(self, layer: str) -> None:
        self.layers.append(layer)

    def pop(self) -> str:
        return self.layers.pop() if len(self.layers) > 1 else self.current


@dataclass
class OverlayStack:
    items: list[Overlay] = field(default_factory=list)
    focus: FocusStack = field(default_factory=FocusStack)

    @property
    def active(self) -> bool:
        return self.top is not None

    @property
    def top(self) -> Overlay | None:
        changed = False
        while self.items and not self.items[-1].active:
            self.items.pop()
            changed = True
        if changed:
            self._sync_focus()
        return self.items[-1] if self.items else None

    def _sync_focus(self) -> None:
        self.focus.layers = ["editor"] + ["overlay"] * len(self.items)

    def push(self, overlay: Overlay) -> None:
        self.items.append(overlay)
        self.focus.push("overlay")

    def remove(self, overlay_id: str) -> bool:
        before = len(self.items)
        self.items = [item for item in self.items if item.id != overlay_id]
        changed = len(self.items) != before
        if changed:
            self._sync_focus()
        return changed

    def pop(self) -> Overlay | None:
        top = self.top
        if top is None:
            return None
        top.close()
        if self.items and self.items[-1] is top:
            self.items.pop()
        self._sync_focus()
        return top

    def clear(self) -> None:
        for item in self.items:
            item.close()
        self.items.clear()
        self._sync_focus()

    def handle_key(self, key: str) -> str:
        top = self.top
        if top is None:
            return ""
        result = top.handle_key(key)
        if not top.active:
            self.items.pop()
            self._sync_focus()
        return result

    def render(self, width: int, height: int, *, color: bool = False) -> tuple[str, ...]:
        top = self.top
        if top is None:
            return ()
        return tuple(top.render(width, height, color=color))


__all__ = ["DiffOverlay", "FocusStack", "Overlay", "OverlayStack", "TextOverlay"]
