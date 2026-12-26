"""Restricted UI rendering hooks for tool calls and results."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol, Sequence

from krelcode.core.messages import ImageBlock
from .stream_format import ToolOutputRecord
from .tui.terminal_caps import TerminalCapabilities
from .tui.terminal_image import render_image

GREEN = "\x1b[32m"
RED = "\x1b[31m"
CYAN = "\x1b[36m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
RESET = "\x1b[0m"
BASH_PREVIEW_LINES = 20


@dataclass(frozen=True)
class ToolRenderContext:
    color: bool
    max_width: int = 120
    inline_lines: int = 8
    expanded: bool = False
    capabilities: Optional[TerminalCapabilities] = None


@dataclass(frozen=True)
class ToolResultRender:
    lines: tuple[str, ...] = ()
    visible_rows: int = 0
    hidden_rows: int = 0


class ToolRenderer(Protocol):
    def render_call(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> Sequence[str] | None: ...

    def render_result(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> ToolResultRender | None: ...


def _styled(text: str, context: ToolRenderContext, style: str) -> str:
    return f"{style}{text}{RESET}" if context.color else text


class BashToolRenderer:
    def render_call(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> Sequence[str] | None:
        command = record.tool_call.arguments.get("command")
        if not isinstance(command, str) or not command.strip():
            return None
        text = f"  $ {' '.join(command.split())}"
        timeout = record.tool_call.arguments.get("timeout")
        if isinstance(timeout, (int, float)) and timeout > 0:
            text += f" ({int(timeout)}s)"
        return (_styled(text, context, BOLD),)

    def render_result(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> ToolResultRender | None:
        if not record.content.strip():
            return ToolResultRender()
        source = record.content.rstrip("\n").splitlines()
        limit = BASH_PREVIEW_LINES
        hidden = max(0, len(source) - limit)
        shown = source[-limit:]
        return ToolResultRender(
            lines=tuple(f"  │ {line}" for line in shown),
            visible_rows=len(shown),
            hidden_rows=hidden,
        )


class WriteFileToolRenderer:
    """Pi-like write presentation: path header + file content preview."""

    def render_call(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> Sequence[str] | None:
        path = record.tool_call.arguments.get("path")
        if isinstance(path, str) and path.strip():
            return (_styled(f"  write {path.strip()}", context, BOLD),)
        return None

    def render_result(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> ToolResultRender | None:
        if record.is_error:
            if not record.content.strip():
                return None
            lines = record.content.rstrip("\n").splitlines()
            return ToolResultRender(
                lines=tuple(f"  │ {line}" for line in lines[:8]),
                visible_rows=min(len(lines), 8),
                hidden_rows=max(0, len(lines) - 8),
            )
        content = record.tool_call.arguments.get("content")
        if not isinstance(content, str) or not content.strip():
            return ToolResultRender()
        lines = content.rstrip("\n").splitlines()
        shown = lines[:10]
        return ToolResultRender(
            lines=tuple(f"  │ {line}" for line in shown),
            visible_rows=len(shown),
            hidden_rows=max(0, len(lines) - len(shown)),
        )


class DiffToolRenderer:
    def render_call(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> Sequence[str] | None:
        path = record.tool_call.arguments.get("path")
        if isinstance(path, str) and path.strip():
            return (_styled(f"  write {path.strip()}", context, BOLD),)
        return None

    def render_result(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> ToolResultRender | None:
        if not record.content.strip() or record.is_error:
            return None
        lines = record.content.rstrip("\n").splitlines()
        shown = lines[:max(1, context.inline_lines)]
        rendered: list[str] = []
        for line in shown:
            style = ""
            if line.startswith(("+++", "---")):
                style = DIM
            elif line.startswith("+"):
                style = GREEN
            elif line.startswith("-"):
                style = RED
            elif line.startswith("@@"):
                style = CYAN
            rendered.append(
                f"  │ {_styled(line, context, style)}" if style
                else f"  │ {line}"
            )
        return ToolResultRender(
            lines=tuple(rendered),
            visible_rows=len(rendered),
            hidden_rows=max(0, len(lines) - len(rendered)),
        )


class ReadFileToolRenderer:
    def render_call(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> Sequence[str] | None:
        path = record.tool_call.arguments.get("path")
        if isinstance(path, str) and path.strip():
            return (_styled(f"  read {path.strip()}", context, BOLD),)
        return None

    def render_result(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> ToolResultRender | None:
        if not record.content.strip():
            return ToolResultRender()
        lines = record.content.rstrip("\n").splitlines()
        shown = lines[:max(1, context.inline_lines)]
        note = ""
        if any("已截断" in line or "truncated" in line.lower() for line in lines):
            note = "  │ （读取结果已截断）"
        rendered = [f"  │ {line}" for line in shown]
        if note:
            rendered.append(note)
        return ToolResultRender(
            lines=tuple(rendered),
            visible_rows=len(rendered),
            hidden_rows=max(0, len(lines) - len(shown)),
        )


class ImageToolRenderer:
    def render_call(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> Sequence[str] | None:
        return None

    def render_result(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> ToolResultRender | None:
        images = [
            block for block in record.blocks
            if isinstance(block, ImageBlock)
        ]
        if not images:
            return None
        lines: list[str] = []
        for block in images:
            image = render_image(
                block.data_b64,
                block.media_type,
                max_width=max(1, context.max_width - 4),
                max_height=max(1, context.inline_lines),
                name=block.alt,
                capabilities=context.capabilities,
            )
            lines.extend(f"  │ {line}" if line else "  │" for line in image.lines)
        return ToolResultRender(
            lines=tuple(lines),
            visible_rows=len(lines),
        )


class PreviewToolRenderer:
    """Safe default for custom tools: path/query summary plus Markdown preview."""

    def render_call(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> Sequence[str] | None:
        return None

    def render_result(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> ToolResultRender | None:
        return None


class ToolRenderRegistry:
    """Tool-name-to-renderer registry with fallback on absence or errors."""

    def __init__(self) -> None:
        self._renderers: dict[str, ToolRenderer] = {}

    def register(
        self,
        name: str,
        renderer: ToolRenderer,
        *,
        replace: bool = False,
    ) -> None:
        normalized = name.strip()
        if not normalized:
            raise ValueError("工具渲染器名称不能为空")
        if not replace and normalized in self._renderers:
            raise ValueError(f"工具渲染器重复注册: {normalized}")
        self._renderers[normalized] = renderer

    def get(self, name: str) -> Optional[ToolRenderer]:
        return self._renderers.get(name)

    def render_call(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> tuple[str, ...] | None:
        renderer = self.get(record.tool_call.name)
        if renderer is None:
            return None
        try:
            rows = renderer.render_call(record, context)
        except Exception:
            return None
        return tuple(rows) if rows else None

    def render_result(
        self,
        record: ToolOutputRecord,
        context: ToolRenderContext,
    ) -> ToolResultRender | None:
        renderer = self.get(record.tool_call.name)
        if renderer is None:
            if any(isinstance(block, ImageBlock) for block in record.blocks):
                renderer = ImageToolRenderer()
            else:
                return None
        try:
            return renderer.render_result(record, context)
        except Exception:
            return None


def default_tool_renderers() -> ToolRenderRegistry:
    registry = ToolRenderRegistry()
    bash = BashToolRenderer()
    for name in ("run_command", "bash", "shell", "exec"):
        registry.register(name, bash)
    diff = DiffToolRenderer()
    registry.register("edit_file", diff)
    registry.register("write_file", WriteFileToolRenderer())
    registry.register("read_file", ReadFileToolRenderer())
    registry.register("view_image", ImageToolRenderer())
    registry.register("render_image", ImageToolRenderer())
    return registry


__all__ = [
    "BashToolRenderer",
    "BASH_PREVIEW_LINES",
    "DiffToolRenderer",
    "WriteFileToolRenderer",
    "ImageToolRenderer",
    "PreviewToolRenderer",
    "ReadFileToolRenderer",
    "ToolRenderContext",
    "ToolRenderRegistry",
    "ToolRenderer",
    "ToolResultRender",
    "default_tool_renderers",
]
