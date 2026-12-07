"""Interactive overlay payloads: choices, help search, tree filters, approval."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence


@dataclass
class ChoiceOverlay:
    """A keyboard-selectable list used by model pickers and approvals."""

    id: str
    title: str = ""
    options: tuple[str, ...] = ()
    selected: int = 0
    active: bool = True

    @property
    def current(self) -> str:
        return self.options[self.selected] if self.options else ""

    def close(self) -> None:
        self.active = False

    def move(self, delta: int) -> None:
        if self.options:
            self.selected = max(0, min(len(self.options) - 1, self.selected + delta))

    def handle_key(self, key: str) -> str:
        if key in {"escape", "q"}:
            self.close()
            return "close"
        if key in {"up", "k"}:
            self.move(-1)
        elif key in {"down", "j"}:
            self.move(1)
        elif key in {"home", "g"}:
            self.selected = 0
        elif key in {"end", "G"}:
            self.selected = max(0, len(self.options) - 1)
        elif key in {"enter", "\r", "\n"}:
            return f"select:{self.selected}"
        return ""

    def render(self, width: int, height: int, *, color: bool = False) -> Sequence[str]:
        lines = [self.title]
        visible = max(1, height - 2)
        start = max(0, min(self.selected - visible // 2, len(self.options) - visible))
        for index in range(start, min(len(self.options), start + visible)):
            marker = "›" if index == self.selected else " "
            lines.append(f" {marker} {self.options[index]}"[:max(1, width)])
        lines.append(" ↑/↓ 选择 · Enter 确认 · Esc 取消"[:max(1, width)])
        return lines


@dataclass
class ApprovalOverlay(ChoiceOverlay):
    """Approval choices with explicit deny-first focus priority."""

    id: str = "approval"
    title: str = "审批"
    options: tuple[str, ...] = ("拒绝", "允许", "始终允许")
    detail: str = ""
    selected: int = 0

    def render(self, width: int, height: int, *, color: bool = False) -> Sequence[str]:
        lines = [self.title]
        if self.detail:
            lines.extend(self.detail.splitlines())
        lines.extend(super().render(width, height - len(lines), color=color)[1:])
        return lines[:max(1, height)]

    def handle_key(self, key: str) -> str:
        decisions = {"n": "reject", "y": "approve", "a": "always"}
        if key in decisions:
            return decisions[key]
        if key in {"q", "escape"}:
            return "reject"
        if key in {"enter", "\r", "\n"}:
            return ("reject", "approve", "always")[min(2, self.selected)]
        return super().handle_key(key)


@dataclass
class HelpOverlay:
    id: str = "help"
    lines: tuple[str, ...] = ()
    scroll: int = 0
    query: str = ""
    searching: bool = False
    active: bool = True

    def close(self) -> None:
        self.active = False

    def _filtered(self) -> list[str]:
        if not self.query:
            return list(self.lines)
        needle = self.query.lower()
        return [line for line in self.lines if needle in line.lower()]

    def handle_key(self, key: str) -> str:
        if self.searching:
            if key in {"escape"}:
                self.searching = False
                self.query = ""
            elif key in {"\x7f", "backspace"}:
                self.query = self.query[:-1]
                self.scroll = 0
            elif len(key) == 1 and key >= " ":
                self.query += key
                self.scroll = 0
            return ""
        if key in {"/", "ctrl+f"}:
            self.searching = True
            return ""
        if key in {"q", "escape"}:
            self.close()
            return "close"
        if key in {"down", "j"}:
            self.scroll += 1
        elif key in {"up", "k"}:
            self.scroll = max(0, self.scroll - 1)
        elif key in {"pagedown", " "}:
            self.scroll += 10
        elif key in {"pageup", "b"}:
            self.scroll = max(0, self.scroll - 10)
        return ""

    def render(self, width: int, height: int, *, color: bool = False) -> Sequence[str]:
        lines = self._filtered()
        page = max(1, height - 2)
        self.scroll = max(0, min(self.scroll, max(0, len(lines) - page)))
        body = lines[self.scroll:self.scroll + page]
        prompt = f" 搜索: {self.query}" if self.searching else " / 搜索 · ↑/↓ 滚动 · q 返回"
        return [*body, prompt[-max(1, width):]]


@dataclass(frozen=True)
class TreeRow:
    id: str
    label: str
    depth: int = 0
    parent: str = ""


@dataclass
class SessionTreeOverlay:
    id: str = "tree"
    rows: tuple[TreeRow, ...] = ()
    selected: int = 0
    folded: set[str] = field(default_factory=set)
    query: str = ""
    show_all: bool = False
    active: bool = True
    on_select: Optional[Callable[[int], None]] = None

    def close(self) -> None:
        self.active = False

    def _visible(self) -> list[TreeRow]:
        visible: list[TreeRow] = []
        hidden_parents: set[str] = set()
        for row in self.rows:
            if row.parent in hidden_parents or row.parent in self.folded:
                hidden_parents.add(row.id)
                continue
            if self.query and self.query.lower() not in row.label.lower():
                continue
            visible.append(row)
        return visible

    def handle_key(self, key: str) -> str:
        rows = self._visible()
        if key in {"escape", "q"}:
            self.close()
            return "close"
        if key in {"down", "j"}:
            self.selected = min(max(0, len(rows) - 1), self.selected + 1)
        elif key in {"up", "k"}:
            self.selected = max(0, self.selected - 1)
        elif key in {"left", "h"}:
            if rows and 0 <= self.selected < len(rows):
                self.folded.add(rows[self.selected].id)
        elif key in {"right", "l"}:
            if rows and 0 <= self.selected < len(rows):
                self.folded.discard(rows[self.selected].id)
        elif key in {"enter", "\r", "\n"} and rows:
            if self.on_select is not None:
                index = self.rows.index(rows[self.selected]) + 1
                self.on_select(index)
                self.close()
                return "select"
            return f"select:{rows[self.selected].id}"
        elif key == "tab":
            self.show_all = not self.show_all
        return ""

    def render(self, width: int, height: int, *, color: bool = False) -> Sequence[str]:
        rows = self._visible()
        page = max(1, height - 2)
        start = max(0, min(self.selected - page // 2, len(rows) - page))
        lines = []
        for index in range(start, min(len(rows), start + page)):
            row = rows[index]
            marker = "›" if index == self.selected else " "
            fold = "▾" if row.id not in self.folded else "▸"
            lines.append(
                f"{marker} {'  ' * row.depth}{fold} {row.label}"[:max(1, width)])
        lines.append(" ↑/↓ 移动 · ←/→ 折叠 · Tab 过滤 · Enter 切换 · q 返回")
        return lines


__all__ = [
    "ApprovalOverlay",
    "ChoiceOverlay",
    "HelpOverlay",
    "SessionTreeOverlay",
    "TreeRow",
    "tree_rows_from_lines",
]


def tree_rows_from_lines(lines: Sequence[str]) -> tuple[TreeRow, ...]:
    """Turn rendered tree text into foldable rows using indentation depth."""
    rows: list[TreeRow] = []
    stack: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        plain = line.strip()
        if not plain:
            continue
        indent = (len(line) - len(line.lstrip(" │├└─"))).__floordiv__(2)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1] if stack else ""
        row_id = f"row-{index}"
        rows.append(TreeRow(row_id, plain, indent, parent))
        stack.append((indent, row_id))
    return tuple(rows)
