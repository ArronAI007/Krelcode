"""Transcript search state for the fullscreen page (pi's tui.altScreen.search).

The surface owns rendering; this module owns "which rows match, which match is
current, and what the search bar says", so the widget stays testable without a
terminal.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .text import fit_line, strip_ansi


@dataclass
class SearchState:
    active: bool = False
    query: str = ""
    matches: list[int] = field(default_factory=list)
    index: int = -1

    def begin(self) -> None:
        self.active = True
        self.query = ""
        self.matches = []
        self.index = -1

    def close(self) -> None:
        self.active = False
        self.query = ""
        self.matches = []
        self.index = -1

    @property
    def current_row(self) -> int | None:
        if 0 <= self.index < len(self.matches):
            return self.matches[self.index]
        return None

    def typed(self, text: str, content: list[str], top: int) -> None:
        self.query += text
        self.recompute(content, top, select_first=True)

    def backspace(self, content: list[str], top: int) -> None:
        self.query = self.query[:-1]
        self.recompute(content, top, select_first=not self.query)

    def recompute(
        self, content: list[str], top: int, *, select_first: bool,
    ) -> None:
        query = self.query.casefold()
        if not query:
            self.matches = []
            self.index = -1
            return
        self.matches = [
            row for row, line in enumerate(content)
            if query in strip_ansi(line).casefold()
        ]
        if not self.matches:
            self.index = -1
            return
        if select_first:
            # 从当前视口往下找第一条，找不到回到第一条（pi 的行为）
            after = [row for row in self.matches if row >= top]
            first = after[0] if after else self.matches[0]
            self.index = self.matches.index(first)

    def step(self, delta: int) -> bool:
        """移动到下/上一个匹配；没有匹配时返回 False。"""
        if not self.matches:
            return False
        self.index = (self.index + delta) % len(self.matches)
        return True

    def bar(self, columns: int) -> str:
        total = len(self.matches)
        position = f"{self.index + 1}/{total}" if total else "无匹配"
        return fit_line(
            f" 搜索: {self.query}  ({position})"
            " · Enter 下一个 · ⇧Enter 上一个 · Esc 关闭",
            columns,
        )

    def highlight(self, line: str) -> str:
        """把可见行里的匹配反显（大小写不敏感，按字符串位置）。"""
        query = self.query
        if not query or not self.active:
            return line
        plain = strip_ansi(line)
        folded = plain.casefold()
        target = query.casefold()
        pieces: list[str] = []
        position = 0
        while True:
            found = folded.find(target, position)
            if found < 0:
                pieces.append(plain[position:])
                break
            pieces.append(plain[position:found])
            pieces.append(
                "\x1b[7m" + plain[found:found + len(query)] + "\x1b[27m")
            position = found + len(query)
        return "".join(pieces)


__all__ = ["SearchState"]
