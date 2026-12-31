"""Small dependency-free Markdown renderer for terminal output."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field

from .tui.markdown_table import (
    is_table_row,
    is_table_separator,
    render_table_block,
)
from .tui.terminal_caps import format_hyperlink, get_capabilities

_BOLD = "\x1b[1m"
_ITALIC = "\x1b[3m"
_DIM = "\x1b[2m"
_CYAN = "\x1b[36m"
_GREEN = "\x1b[32m"
_RESET = "\x1b[0m"

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_UNORDERED_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_ORDERED_RE = re.compile(r"^(\s*)(\d+\.)\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_TABLE_RULE_RE = re.compile(
    r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")


@dataclass
class MarkdownState:
    in_fence: bool = False
    fence_label: str = ""
    table_lines: list[str] = field(default_factory=list)
    table_confirmed: bool = False


def _table_width() -> int:
    columns = shutil.get_terminal_size((80, 24)).columns
    return max(20, columns - 1)


def render_markdown(text: str, enabled: bool = True) -> str:
    """Render Markdown to terminal-oriented text while preserving structure."""
    state = MarkdownState()
    source = text.split("\n")
    rendered: list[str] = []
    index = 0
    while index < len(source):
        line = source[index]
        if (
            not state.in_fence
            and is_table_row(line)
            and index + 1 < len(source)
            and is_table_separator(source[index + 1])
        ):
            end = index + 2
            while end < len(source) and is_table_row(source[end]):
                end += 1
            block = render_table_block(
                source[index:end],
                inline=lambda cell: _inline(cell, enabled),
                enabled=enabled,
                max_width=_table_width(),
            )
            if block is not None:
                rendered.extend(block)
                index = end
                continue
        rendered.append(render_markdown_line(line, state, enabled))
        index += 1
    return "\n".join(rendered)


def render_markdown_line(
    line: str,
    state: MarkdownState,
    enabled: bool = True,
) -> str:
    stripped = line.lstrip()
    if stripped.startswith(("```", "~~~")):
        if state.in_fence:
            state.in_fence = False
            state.fence_label = ""
            return _style("  └─", enabled, _DIM)
        state.in_fence = True
        state.fence_label = stripped[3:].strip()
        label = state.fence_label or "code"
        return _style(f"  ┌─ {label}", enabled, _DIM)
    if state.in_fence:
        return _style(f"  │ {line}", enabled, _GREEN)
    if not line:
        return ""
    if re.fullmatch(r"\s*(?:---+|\*\*\*+|___+)\s*", line):
        return _style("─" * 32, enabled, _DIM)
    heading = _HEADING_RE.match(line)
    if heading:
        title = _inline(heading.group(1), enabled)
        return _style(f"▌ {title}", enabled, _BOLD + _CYAN)
    quote = _QUOTE_RE.match(line)
    if quote:
        return _style("│ ", enabled, _CYAN) + _inline(quote.group(1), enabled)
    task = re.match(r"^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$", line)
    if task:
        mark = "☑" if task.group(2).lower() == "x" else "☐"
        return f"{task.group(1)}{mark} {_inline(task.group(3), enabled)}"
    unordered = _UNORDERED_RE.match(line)
    if unordered:
        return (
            unordered.group(1)
            + _style("• ", enabled, _CYAN)
            + _inline(unordered.group(2), enabled)
        )
    ordered = _ORDERED_RE.match(line)
    if ordered:
        return (
            ordered.group(1)
            + _style(ordered.group(2) + " ", enabled, _CYAN)
            + _inline(ordered.group(3), enabled)
        )
    if _TABLE_RULE_RE.match(line):
        cells = _table_cells(line)
        return "─".join("─" * max(3, len(cell) + 2) for cell in cells)
    if "|" in line and line.strip().startswith("|"):
        cells = _table_cells(line)
        return " │ ".join(_inline(cell, enabled) for cell in cells)
    return _inline(line, enabled)


def _table_cells(line: str) -> list[str]:
    value = line.strip().strip("|")
    return [cell.strip() for cell in value.split("|")]


def _inline(text: str, enabled: bool) -> str:
    placeholders: list[str] = []

    def protect_code(match: re.Match[str]) -> str:
        placeholders.append(_style(match.group(1), enabled, _CYAN))
        return f"\x00{len(placeholders) - 1}\x00"

    protected = _INLINE_CODE_RE.sub(protect_code, text)
    protected = _LINK_RE.sub(
        lambda match: (
            format_hyperlink(match.group(1), match.group(2), enabled=True)
            if enabled and get_capabilities().hyperlinks
            else match.group(1)
            + (
                _style(f" ({match.group(2)})", enabled, _DIM)
                if enabled else f" ({match.group(2)})"
            )
        ),
        protected,
    )
    protected = _BOLD_RE.sub(
        lambda match: _style(match.group(1), enabled, _BOLD),
        protected,
    )
    protected = _ITALIC_RE.sub(
        lambda match: _style(match.group(1), enabled, _ITALIC),
        protected,
    )
    protected = _STRIKE_RE.sub(
        lambda match: _style(match.group(1), enabled, _DIM),
        protected,
    )
    for index, value in enumerate(placeholders):
        protected = protected.replace(f"\x00{index}\x00", value)
    return protected


def render_inline(text: str, enabled: bool = True) -> str:
    """Render inline Markdown without interpreting block structure."""
    return _inline(text, enabled)


def _style(text: str, enabled: bool, style: str) -> str:
    if not enabled or not text:
        return text
    return f"{style}{text}{_RESET}"


class MarkdownStream:
    """Flush complete Markdown lines while retaining inline streaming for prose."""

    def __init__(self, enabled: bool = True, *, soft_limit: int = 360) -> None:
        self.enabled = enabled
        self.soft_limit = max(80, soft_limit)
        self.state = MarkdownState()
        self._pending = ""
        self._passthrough_line = False
        self._inline_carry = ""

    @staticmethod
    def _safe_inline_prefix(text: str) -> tuple[str, str]:
        """Split a partial line before an unfinished inline Markdown marker.

        Streaming chunks can split ``**bold**`` or a backtick span across
        several deltas.  Emitting the incomplete prefix would leak raw
        Markdown markers into the transcript, so keep only the unfinished
        suffix in the carry buffer.
        """
        index = 0
        length = len(text)
        while index < length:
            char = text[index]
            if char == "`":
                run = 1
                while index + run < length and text[index + run] == "`":
                    run += 1
                marker = "`" * run
                end = text.find(marker, index + run)
                if end == -1:
                    return text[:index], text[index:]
                index = end + run
                continue
            if char == "*":
                if text.startswith("**", index):
                    end = text.find("**", index + 2)
                    if end == -1:
                        return text[:index], text[index:]
                    index = end + 2
                    continue
                if index + 1 < length and not text[index + 1].isspace():
                    end = text.find("*", index + 1)
                    if end == -1:
                        return text[:index], text[index:]
                    index = end + 1
                    continue
                index += 1
                continue
            if char == "~" and text.startswith("~~", index):
                end = text.find("~~", index + 2)
                if end == -1:
                    return text[:index], text[index:]
                index = end + 2
                continue
            index += 1
        return text, ""

    def feed(self, text: str) -> str:
        if not text:
            return ""
        if self._passthrough_line:
            passthrough: list[str] = []
            remaining = text
            while "\n" in remaining:
                part, remaining = remaining.split("\n", 1)
                combined = self._inline_carry + part
                self._inline_carry = ""
                prefix, carry = self._safe_inline_prefix(combined)
                if prefix:
                    passthrough.append(render_inline(prefix, self.enabled))
                if carry:
                    passthrough.append(render_inline(carry, self.enabled))
                passthrough.append("\n")
                self._passthrough_line = False
                if remaining:
                    passthrough.append(self.feed(remaining))
                    return "".join(passthrough)
                return "".join(passthrough)
            if remaining:
                combined = self._inline_carry + remaining
                prefix, carry = self._safe_inline_prefix(combined)
                self._inline_carry = carry
                if prefix:
                    passthrough.append(render_inline(prefix, self.enabled))
            return "".join(passthrough)
        self._pending += text
        output: list[str] = []
        while "\n" in self._pending:
            line, self._pending = self._pending.split("\n", 1)
            output.append(self._feed_line(line))
        if (
            self._pending
            and not self.state.in_fence
            and not self.state.table_lines
            and not self._looks_markdown_block(self._pending)
        ):
            combined = self._inline_carry + self._pending
            self._pending = ""
            self._passthrough_line = True
            prefix, carry = self._safe_inline_prefix(combined)
            self._inline_carry = carry
            if prefix:
                output.append(render_inline(prefix, self.enabled))
        elif (
            len(self._pending) >= self.soft_limit
            and not self.state.in_fence
            and not self.state.table_lines
        ):
            output.append(render_markdown_line(
                self._pending, self.state, self.enabled))
            self._pending = ""
            self._passthrough_line = True
        return "".join(output)

    def _feed_line(self, line: str) -> str:
        state = self.state
        if state.in_fence:
            return render_markdown_line(line, state, self.enabled) + "\n"
        if state.table_confirmed:
            if is_table_row(line):
                state.table_lines.append(line)
                return ""
            return self._flush_table() + self._feed_line(line)
        if len(state.table_lines) == 1:
            if is_table_separator(line):
                state.table_lines.append(line)
                state.table_confirmed = True
                return ""
            previous = state.table_lines.pop()
            rendered = render_markdown_line(previous, state, self.enabled)
            return rendered + "\n" + self._feed_line(line)
        if is_table_row(line):
            state.table_lines = [line]
            return ""
        return render_markdown_line(line, state, self.enabled) + "\n"

    def _flush_table(self, *, final: bool = False) -> str:
        state = self.state
        lines = state.table_lines
        confirmed = state.table_confirmed
        state.table_lines = []
        state.table_confirmed = False
        if not lines:
            return ""
        if confirmed:
            block = render_table_block(
                lines,
                inline=lambda cell: _inline(cell, self.enabled),
                enabled=self.enabled,
                max_width=_table_width(),
            )
            rendered = block if block is not None else [
                render_markdown_line(line, state, self.enabled)
                for line in lines
            ]
        else:
            rendered = [
                render_markdown_line(line, state, self.enabled)
                for line in lines
            ]
        if final:
            return "\n".join(rendered)
        return "".join(line + "\n" for line in rendered)

    def finish(self) -> str:
        if self._passthrough_line:
            carry = self._inline_carry
            self._inline_carry = ""
            self._passthrough_line = False
            return render_inline(carry, self.enabled) if carry else ""
        state = self.state
        if state.table_lines:
            pending = self._pending
            self._pending = ""
            if pending:
                if state.table_confirmed and is_table_row(pending):
                    state.table_lines.append(pending)
                elif (
                    len(state.table_lines) == 1
                    and is_table_separator(pending)
                ):
                    state.table_lines.append(pending)
                    state.table_confirmed = True
                else:
                    table_text = self._flush_table(final=True)
                    was_passthrough = self._passthrough_line
                    self._passthrough_line = False
                    pending_text = (
                        render_inline(pending, self.enabled)
                        if was_passthrough
                        else render_markdown_line(
                            pending, state, self.enabled)
                    )
                    return table_text + (
                        "\n" if table_text else "") + pending_text
            return self._flush_table(final=True)
        if not self._pending:
            return ""
        pending = self._pending
        was_passthrough = self._passthrough_line
        self._pending = ""
        self._passthrough_line = False
        return (
            render_inline(pending, self.enabled)
            if was_passthrough
            else render_markdown_line(pending, self.state, self.enabled)
        )

    def reset(self) -> None:
        self.state = MarkdownState()
        self._pending = ""
        self._passthrough_line = False
        self._inline_carry = ""

    @staticmethod
    def _looks_markdown_block(text: str) -> bool:
        stripped = text.lstrip()
        return bool(
            stripped.startswith(("#", ">", "|", "```", "~~~"))
            or re.match(r"^(?:[-*+](?:\s|$)|\d+\.(?:\s|$))", stripped)
            or "**" in text
            or "|" in text
            or "`" in text
            or "~~" in text
            or re.search(r"\[[^\]\n]+\]\(", text)
        )


__all__ = [
    "MarkdownState",
    "MarkdownStream",
    "render_markdown",
    "render_markdown_line",
    "render_inline",
]
