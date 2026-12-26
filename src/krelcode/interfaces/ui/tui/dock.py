"""Component wrappers for the bottom panel/status/input dock."""

from __future__ import annotations

from dataclasses import dataclass, field
from ..input_view import InputWindow, build_bottom_lines


@dataclass
class Status:
    text: str = ""

    def render(self, width: int) -> list[str]:
        return [self.text] if self.text else []

    def invalidate(self) -> None:
        return None


@dataclass
class PanelDock:
    lines: tuple[str, ...] = ()

    def render(self, width: int) -> list[str]:
        return list(self.lines)

    def invalidate(self) -> None:
        return None


@dataclass
class InputDock:
    text: str = ""
    cursor_row: int = 0
    cursor_column: int | None = None
    panels: tuple[str, ...] = ()
    status: Status = field(default_factory=Status)
    suggestions: tuple[str, ...] = ()
    color: bool = False
    visible: bool = False
    window: InputWindow = field(
        default_factory=lambda: InputWindow((), 0, 0, 0, 0))

    def render(self, width: int, rows: int) -> list[str]:
        status_lines = self.status.render(width)
        status = status_lines[0] if status_lines else ""
        lines, self.window = build_bottom_lines(
            text=self.text,
            cursor_row=self.cursor_row,
            cursor_column=self.cursor_column,
            panels=self.panels,
            status=status,
            suggestions=self.suggestions,
            columns=width,
            rows=rows,
            color=self.color,
            visible=self.visible,
        )
        return lines

    def invalidate(self) -> None:
        return None


@dataclass
class BottomDock:
    panels: PanelDock = field(default_factory=PanelDock)
    input: InputDock = field(default_factory=InputDock)

    def render(self, width: int, rows: int) -> list[str]:
        self.input.panels = self.panels.lines
        return self.input.render(width, rows)

    def invalidate(self) -> None:
        self.panels.invalidate()
        self.input.invalidate()


__all__ = ["BottomDock", "InputDock", "PanelDock", "Status"]
