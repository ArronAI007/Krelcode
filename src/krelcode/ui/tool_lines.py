"""工具结果面板：宽度跟随终端、阴影行着色（pi 的整宽结果块）。

拆出原因：``ui/render.py`` 接近单文件体积上限，而这两件事只依赖
"当前终端多宽"与"是否上色"，是独立可测的呈现规则。

单向依赖：本模块不 import render（常量与宽度计算都定义在这里），
``render`` 反过来从这里取，避免循环导入。
"""

from __future__ import annotations

import os
import re
import unicodedata

__all__ = [
    "RESET",
    "TOOL_PANEL_BG",
    "TOOL_PANEL_FG",
    "TOOL_PANEL_MAX_WIDTH",
    "TOOL_PANEL_MIN_WIDTH",
    "TOOL_PANEL_WIDTH",
    "ToolLineMixin",
    "visible_width",
    "wrap_tool_content",
]

RESET = "\x1b[0m"
TOOL_PANEL_BG = "\x1b[48;5;236m"
TOOL_PANEL_FG = "\x1b[38;5;252m"
TOOL_PANEL_WIDTH = 78
#: 工具块宽度跟随终端；夹在 [40, 120] 防极端宽度
TOOL_PANEL_MIN_WIDTH = 40
TOOL_PANEL_MAX_WIDTH = 120

_ANSI_SGR = re.compile(r"\x1b\[[0-9;]*m")


def visible_width(text: str) -> int:
    """终端可见宽度；忽略 ANSI，CJK 宽字符按 2 列计算。"""
    plain = _ANSI_SGR.sub("", text)
    return sum(
        2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        for ch in plain)


def wrap_tool_content(text: str, width: int = 120) -> list[str]:
    """Hard-wrap overlong physical lines while preserving empty rows."""
    lines: list[str] = []
    for line in text.splitlines() or [""]:
        if not line:
            lines.append("")
            continue
        lines.extend(line[start:start + width] for start in range(0, len(line), width))
    return lines


class ToolLineMixin:
    """宿主（``StreamRenderer``）需提供 ``_color`` 与 ``_write``。"""

    _color: bool

    def _write(self, text: str) -> None:  # pragma: no cover - 由宿主实现
        raise NotImplementedError

    def _panel_width(self) -> int:
        """工具块宽度：跟随终端，夹在 [40, 120]。"""
        try:
            columns = os.get_terminal_size().columns
        except OSError:
            return TOOL_PANEL_WIDTH
        return max(TOOL_PANEL_MIN_WIDTH, min(TOOL_PANEL_MAX_WIDTH, columns - 4))

    def _panel_line(self, text: str) -> None:
        if self._color:
            self._write(f"{TOOL_PANEL_BG}{TOOL_PANEL_FG}{text}")
            padding = max(0, self._panel_width() - visible_width(text))
            if padding:
                if RESET in text:
                    self._write(f"{RESET}{TOOL_PANEL_BG}{TOOL_PANEL_FG}")
                self._write(" " * padding)
            self._write(RESET + "\n")
        else:
            self._write(text + "\n")

    def _tool_inline_block(
        self, index: int, content: str, max_lines: int,
    ) -> int:
        """Render the first result rows and return the visible count."""
        if not content.strip():
            return 0
        lines = wrap_tool_content(content)
        shown = lines[:max_lines]
        for line in shown:
            self._panel_line(f"  │ {line}")
        hidden = len(lines) - len(shown)
        if hidden > 0:
            self._panel_line(
                f"  │ … 另有 {hidden} 行（/tool-output {index} 展开）")
        return len(shown)
