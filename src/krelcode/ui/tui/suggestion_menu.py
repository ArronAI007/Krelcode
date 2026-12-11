"""Selection and rendering state for slash-command suggestions."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


@dataclass
class SuggestionMenu:
    results: list[tuple[str, str]] = field(default_factory=list)
    signature: tuple[str, ...] = ()
    index: int | None = None

    def sync(self, matches: list[tuple[str, str]]) -> None:
        signature = tuple(name for name, _ in matches)
        if signature == self.signature:
            return
        self.signature = signature
        self.results = list(matches)
        self.index = 0 if matches else None

    def move(self, delta: int) -> bool:
        if not self.results:
            return False
        current = self.index or 0
        self.index = (current + delta) % len(self.results)
        return True

    def selected(self) -> tuple[str, str] | None:
        if self.index is None or not self.results:
            return None
        index = max(0, min(self.index, len(self.results) - 1))
        return self.results[index]

    def render(
        self,
        matches: list[tuple[str, str]],
        *,
        indent: str,
        columns: int,
        color: bool,
        cyan: str,
        reset: str,
        truncate: Callable[[str, int], str],
    ) -> list[str]:
        name_column = min(
            20,
            max((len(name) for name, _ in matches), default=0),
        )
        lines: list[str] = []
        for suggestion_index, (name, description) in enumerate(matches):
            spacing = " " * max(2, name_column - len(name) + 2)
            line = truncate(
                f"{indent}{name}{spacing}{description}",
                max(1, columns - 1),
            )
            if color:
                line = truncate(
                    f"{indent}{cyan}{name}{reset}{spacing}{description}",
                    max(1, columns - 1),
                )
            if suggestion_index == self.index:
                line = f"\x1b[7m{line}\x1b[27m"
            lines.append(line)
        return lines


__all__ = ["SuggestionMenu"]
