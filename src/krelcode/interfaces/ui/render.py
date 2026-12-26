"""事件渲染器：EventBus 的旁路订阅者，负责流式输出与上色。

内核不知道渲染器的存在；渲染器只消费事件。
write/color 均可注入，测试无需真实终端。
"""

from __future__ import annotations

import os
import sys
import time
from typing import Callable, Dict, Optional

from krelcode.core.redact import SecretRedactor
from krelcode.core.messages import ToolCall
from .terminal_markdown import MarkdownStream, render_markdown
from .role_style import ROLE_ANSWER, ROLE_THINKING, ROLE_USER
from .stream_format import (
    ToolOutputRecord,
    find_tool_output,
    reconcile_stream_text,
    register_streaming_tool_call,
    register_tool_call,
    streaming_tool_record,
    tool_header_line,
    tool_key,
    tool_preview_line,
    tool_result_line,
    tool_running_line,
    tool_status,
)
from .tool_lines import TOOL_PANEL_BG, ToolLineMixin
from .tool_blocks import block_preview_lines, expanded_panel_lines, tool_block_lines, with_shell_timing
from .tool_renderers import (
    ToolRenderContext,
    ToolRenderRegistry,
    ToolRenderer,
    default_tool_renderers,
)
from .tui.terminal_caps import get_capabilities
from .tui.graphemes import truncate_columns
from .tool_format import (
    format_tool_arguments as _format_tool_arguments,
    truncate_text as _truncate_text,
)
__all__ = [
    "RESET",
    "TOOL_PANEL_BG",
    "StreamRenderer",
]
from krelcode.core.events import ErrorOccurred, HookTriggered, LLMStreamDelta, LLMThinkingDelta, LLMToolCallArgumentsDelta, LLMToolCallStartedDelta, PermissionDenied, PlanUpdated, QueryPhaseChanged, RunFinished, RunStarted, SubagentFinished, SubagentSpawned, SubagentStateChanged, ToolCallCompleted, ToolCallStarted, ToolOutputDelta, ToolProgress, UserInputRequested, UserInputResolved, UserSteered
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import ContextAssembled, ContextCompressed, ContextMicrocompacted

from .tool_color import (  # noqa: E402 - re-exported terminal color helpers
    BOLD as BOLD, CYAN as CYAN, DIM as DIM, GREEN as GREEN, RED as RED, RESET as RESET,
    colorize_diff as colorize_diff, colorize_markdown as colorize_markdown,
)
MAGENTA = "\x1b[35m"
HERMES_GOLD = "\x1b[38;2;255;215;0m"
HERMES_AMBER = "\x1b[38;2;255;191;0m"
HERMES_BRONZE = "\x1b[38;2;205;127;50m"
HERMES_GOLD_256 = "\x1b[38;5;220m"
HERMES_AMBER_256 = "\x1b[38;5;214m"
HERMES_BRONZE_256 = "\x1b[38;5;173m"
# 行首标记：❯ 用户输入、✻ 思考、⏺ 回答；颜色与底色由 role_style 统一管理。
ASSISTANT_MARK = "⏺ "
RESULT_MARK = "⎿ "
THINKING_MARK = "✻ "
USER_MARK = "❯ "
USER_STYLE = BOLD + CYAN
THINKING_STYLE = DIM + MAGENTA
ANSWER_STYLE = BOLD + GREEN
#: pi 风格：思考中的实时指示是一行暗色 ``Thinking...``
THINKING_LIVE = "Thinking..."
THINKING_COLLAPSED = f"{THINKING_MARK}模型思考完成 · /thinking 展开"
THINKING_COLLAPSED_CLICKABLE = f"{THINKING_MARK}模型思考完成 · 点击展开"

TOOL_OUTPUT_EXPANDED_LINES = 120
TOOL_OUTPUT_EXPANDED_CHARS = 12_000
#: 工具结果默认内联展示的行数（pi 风格：先给几行，完整看 /tool-output）
TOOL_INLINE_LINES = 3

REWRITE_LINE = "\r\x1b[2K"
def auto_color() -> bool:
    """tty 且未设置 NO_COLOR 时才上色。"""
    return bool(sys.stdout.isatty()) and not os.environ.get("NO_COLOR")

def _default_write(s: str) -> None:
    sys.stdout.write(s)
    sys.stdout.flush()


class StreamRenderer(ToolLineMixin):
    """把事件流渲染到终端：LLM 文本增量流式打印，工具活动打状态行。"""

    def __init__(
        self,
        write: Optional[Callable[[str], None]] = None,
        color: Optional[bool] = None,
        redactor: Optional[SecretRedactor] = None,
        on_tool_line: Optional[Callable[[int], None]] = None,
        on_thinking_line: Optional[Callable[[], None]] = None,
        on_thinking_delta: Optional[Callable[[str], None]] = None,
        on_stream_start: Optional[Callable[[], int]] = None,
        on_stream_replace: Optional[Callable[[int, str], None]] = None,
        tool_lines_clickable: bool = False,
        show_thinking: bool = False,
        tool_renderers: Optional[ToolRenderRegistry] = None,
        on_role: Optional[Callable[[str], None]] = None,
        on_tool_block: Optional[Callable[
            [int, tuple[str, ...], tuple[str, ...]], None]] = None,
    ) -> None:
        self._raw_write = write or _default_write
        self._redactor = redactor
        self._color = auto_color() if color is None else color
        self._streaming = False
        self._thinking = False
        self._thinking_summary_shown = False
        self._thinking_line_live = False
        self._at_line_start = True
        self._on_tool_line = on_tool_line
        self._on_tool_block = on_tool_block
        self._tool_output_toggler: Optional[Callable[[str], bool | None]] = None
        self._on_thinking_line = on_thinking_line
        self._on_thinking_delta = on_thinking_delta
        self._on_stream_start = on_stream_start
        self._on_stream_replace = on_stream_replace
        self._on_role = on_role
        self._thinking_expander: Optional[Callable[[], bool]] = None
        self._tool_lines_clickable = tool_lines_clickable
        self.tool_renderers = tool_renderers or default_tool_renderers()
        #: 默认仅显示一行 Thinking 摘要，完整正文由用户显式展开
        self.show_thinking = bool(show_thinking)
        self._markdown = MarkdownStream(enabled=self._color)
        # 仅 UI 层保留最近一轮完整 thinking；绝不写入 AgentLoop.history。
        self.thinking_text = ""
        self._thinking_expanded_text = ""
        self._stream_text = ""
        self._stream_anchor: Optional[int] = None
        self.tool_outputs: list[ToolOutputRecord] = []
        self._tool_by_call_id: Dict[str, ToolOutputRecord] = {}
        self._tool_key_by_index: Dict[int, str] = {}
        self._live_tool_key: Optional[str] = None

    @property
    def output_active(self) -> bool:
        """Whether model text or reasoning is currently being written."""
        return (
            self._streaming
            or self._thinking
            or self._live_tool_key is not None
        )

    def _write(self, s: str) -> None:
        # 所有终端输出都经此出口：脱敏后统一写出
        if self._redactor is not None:
            s = self._redactor.redact(s)
        self._raw_write(s)
        if s:
            self._at_line_start = s.endswith("\n")

    def _ensure_newline(self) -> None:
        """只在当前行仍有内容时换行，避免模型自带尾部换行时出现空行。"""
        if not self._at_line_start:
            self._write("\n")

    # EventBus handler（同步即可）
    def _style(self, text: str, style: str) -> str:
        return f"{style}{text}{RESET}" if self._color else text

    def _mark(self, mark: str) -> str:
        """Tool/result marker (cyan); answer uses its own green marker."""
        return self._style(mark, CYAN)

    def _answer_mark(self) -> str:
        return self._style(ASSISTANT_MARK, ANSWER_STYLE)

    def _thinking_text(self, text: str) -> str:
        return self._style(text, THINKING_STYLE)

    def _set_role(self, role: str) -> None:
        if self._on_role is not None:
            self._on_role(role)

    def __call__(self, event: AgentEvent) -> None:
        if isinstance(event, RunStarted):
            # 新一轮开始前清空缓存；上一轮的 thinking 在 idle 期间仍可展开。
            self._finish_live_tool_line()
            self._end_thinking()
            self._end_stream_only()
            self.thinking_text = ""
            self._thinking_expanded_text = ""
            self._thinking_summary_shown = False
            self._stream_text = ""
            self._stream_anchor = None
            self._markdown.reset()
            # 工具调用 ID 只在单轮内保证唯一；新轮次必须重新映射，
            # 否则常见的 "c1" 会错误复用上一轮输出。
            self._tool_by_call_id.clear()
            self._tool_key_by_index.clear()
            self._set_role(ROLE_USER)
            return
        if isinstance(event, LLMThinkingDelta):
            if not event.text:
                return
            if not self._thinking:
                self._end_stream_only()
                if self.thinking_text:
                    self.thinking_text = self.thinking_text.rstrip("\n") + "\n\n"
                self._thinking = True
                self._set_role(ROLE_THINKING)
                if not self._thinking_summary_shown:
                    self._thinking_line_live = True
                    self._write(self._thinking_text(
                        f"{THINKING_MARK}{THINKING_LIVE}"))
            # 默认不输出 reasoning 正文；只缓存原始 Markdown，等待 /thinking。
            self.thinking_text += event.text
            if self._on_thinking_delta is not None:
                self._on_thinking_delta(event.text)
            return
        # 任何非思考事件：先把本轮折叠状态收束为一行。
        self._end_thinking()
        if isinstance(event, LLMToolCallStartedDelta):
            self.end_stream()
            record = self._register_streaming_tool_call(
                event.index, event.call_id, event.name)
            key = self._tool_key(record.tool_call)
            if self._live_tool_key != key:
                live_record = self._tool_by_call_id.get(self._live_tool_key or "")
                if live_record is not None and not live_record.execution_started:
                    self._live_tool_key = key
                    self._write(REWRITE_LINE + tool_preview_line(
                        record, self._mark(ASSISTANT_MARK), _truncate_text))
                    return
                self._pause_live_tool_line()
                self._live_tool_key = key
                self._write(tool_preview_line(
                    record, self._mark(ASSISTANT_MARK), _truncate_text))
            return
        if isinstance(event, LLMToolCallArgumentsDelta):
            preview_record = self._streaming_tool_record(event.index)
            if preview_record is None or not event.partial_json:
                return
            preview_record.argument_stream += event.partial_json
            if self._live_tool_key == self._tool_key(preview_record.tool_call):
                self._write(REWRITE_LINE + tool_preview_line(
                    preview_record,
                    self._mark(ASSISTANT_MARK),
                    _truncate_text,
                ))
            return
        if isinstance(event, LLMStreamDelta):
            self._finish_live_tool_line()
            if not self._streaming:
                self._stream_text = ""
                if self._on_stream_start is not None:
                    self._stream_anchor = self._on_stream_start()
                self._set_role(ROLE_ANSWER)
                self._write(self._answer_mark())
                self._streaming = True
            self._stream_text += event.text
            rendered = self._markdown.feed(event.text)
            if rendered:
                self._write(rendered)
        elif isinstance(event, ToolCallStarted):
            self.end_stream()
            record = self._register_tool_call(event.tool_call)
            self._start_live_tool_line(record)
        elif isinstance(event, ToolOutputDelta):
            output_record = self._append_tool_output(event)
            if output_record is not None:
                self._refresh_live_tool_line(output_record)
        elif isinstance(event, ToolCallCompleted):
            self.end_stream()
            self._render_tool_result(event)
        elif isinstance(event, ToolProgress):
            progress_record = self._tool_by_call_id.get(event.tool_call_id)
            if progress_record is not None:
                progress_record.progress = " ".join(event.message.split())
                self._refresh_live_tool_line(progress_record)
        elif isinstance(event, QueryPhaseChanged):
            return
        elif isinstance(event, PlanUpdated):
            return
        elif isinstance(event, UserInputRequested):
            self._finish_live_tool_line()
            self.end_stream()
            self._write(f"  {self._mark(ASSISTANT_MARK)}{event.prompt}\n")
            for index, option in enumerate(event.options, 1):
                self._write(f"    {index}. {option}\n")
            if event.options:
                hint = "输入序号/选项" + (
                    "，或直接输入自定义回答" if event.allow_free_text else "")
                self._write(f"    {hint}\n")
        elif isinstance(event, UserInputResolved):
            return
        elif isinstance(event, PermissionDenied):
            self._finish_live_tool_line()
            self.end_stream()
            self._write(
                f"  {self._mark(RESULT_MARK)}✗ {event.tool_call.name} 被拒绝: {event.reason}\n")
        elif isinstance(event, HookTriggered):
            if event.system_message:
                self._finish_live_tool_line()
                self.end_stream()
                self._write(
                    f"  {self._mark(RESULT_MARK)}hook {event.trigger}: "
                    f"{event.system_message}\n")
        elif isinstance(event, UserSteered):
            self._finish_live_tool_line()
            self.end_stream()
            preview = truncate_columns(event.text, 60)
            self._write(f"  {self._mark(RESULT_MARK)}插话已注入: {preview}\n")
        elif isinstance(event, SubagentSpawned):
            self._finish_live_tool_line()
            self.end_stream()
            task = truncate_columns(event.task, 60)
            definition = f" [{event.definition}]" if event.definition else ""
            self._write(
                f"  {self._mark(ASSISTANT_MARK)}agent {event.agent_id}"
                f"{definition} 启动: {task}\n")
        elif isinstance(event, SubagentStateChanged):
            # 终态由 SubagentFinished 单独渲染，避免同一状态打印两遍。
            if event.status in {"paused", "running"}:
                self._finish_live_tool_line()
                self.end_stream()
                reason = f": {event.reason}" if event.reason else ""
                self._write(
                    f"  {self._mark(RESULT_MARK)}agent {event.agent_id} "
                    f"{event.status}{reason}\n")
        elif isinstance(event, SubagentFinished):
            self._finish_live_tool_line()
            self.end_stream()
            detail = f": {event.preview}" if event.preview else ""
            self._write(
                f"  {self._mark(RESULT_MARK)}agent {event.agent_id} "
                f"{event.status}{detail}\n")
        elif isinstance(event, ContextAssembled):
            # 仅由 /context、TUI 面板、recorder 与 SDK 消费，不污染正文。
            return
        elif isinstance(event, ContextMicrocompacted):
            # Microcompaction is visible in panels/JSONL; keep the answer surface clean.
            return
        elif isinstance(event, ContextCompressed):
            self._finish_live_tool_line()
            self.end_stream()
            generation = (
                f" · generation {event.generation}"
                if event.generation else "")
            self._write(
                f"  {self._mark(RESULT_MARK)}历史已压缩: "
                f"{event.before_tokens} → {event.after_tokens} tokens"
                f"{generation}\n")
        elif isinstance(event, ErrorOccurred):
            self._finish_live_tool_line()
            self.end_stream()
            self._write(
                f"  {self._mark(RESULT_MARK)}✗ {event.context}: {event.error}\n")
        elif isinstance(event, RunFinished):
            self._finish_live_tool_line()
            if self._streaming:
                self._end_stream_only()
                self._set_role(ROLE_ANSWER)
                self._reconcile_streamed_text(event.final_text)
                self._set_role("")
            else:
                # 未经流式的最终文本（如 max_steps/卡死中止的系统消息）
                self._set_role(ROLE_ANSWER)
                rendered = render_markdown(event.final_text, self._color)
                self._write(f"{self._answer_mark()}{rendered}")
                self._ensure_newline()
                self._set_role("")
            self._stream_anchor = None
            self._stream_text = ""

    def end_stream(self) -> None:
        """结束当前流式行（工具活动插入前调用）。"""
        self._end_thinking()
        self._end_stream_only()
        self._set_role("block")

    def _end_stream_only(self) -> None:
        if self._streaming:
            tail = self._markdown.finish()
            if tail:
                self._write(tail)
            self._ensure_newline()
            self._markdown.reset()
            self._streaming = False
        self._set_role("")

    def _reconcile_streamed_text(self, final_text: str) -> None:
        """Replace the last streamed assistant segment with the final snapshot."""
        if (
            self._on_stream_replace is None
            or self._stream_anchor is None
            or self._stream_text.rstrip("\n") == final_text.rstrip("\n")
        ):
            return
        rendered = reconcile_stream_text(
            final_text,
            color=self._color,
            mark=self._answer_mark(),
            redactor=self._redactor,
        )
        self._on_stream_replace(self._stream_anchor, rendered)

    def _end_thinking(self) -> None:
        if not self._thinking:
            return
        self._thinking = False
        self._set_role(ROLE_THINKING)
        try:
            live = self._thinking_line_live
            self._thinking_line_live = False
            content = self.thinking_text.strip("\n")
            if not content.strip():
                return
            if self._on_thinking_line is not None:
                # 全屏页：surface 会把这一行替换成可折叠的 Thinking 块
                if self._thinking_summary_shown:
                    return
                clickable = self._tool_lines_clickable
                summary = (
                    THINKING_COLLAPSED_CLICKABLE if clickable
                    else THINKING_COLLAPSED
                )
                summary = self._thinking_text(summary)
                if live:
                    self._write(REWRITE_LINE + summary + "\n")
                else:
                    self._write(summary + "\n")
                self._thinking_summary_shown = True
                self._on_thinking_line()
                return
            if not self.show_thinking:
                # 默认折叠：只留一行摘要（Ctrl+T / /thinking 展开）
                header = self._thinking_text(
                    f"{THINKING_MARK}Thinking · /thinking 展开")
                self._write(
                    (REWRITE_LINE if live else "") + header + "\n")
                self._thinking_summary_shown = True
                return
            # 展开态：直接内联展示推理正文
            continued = bool(
                self._thinking_expanded_text
                and content.startswith(self._thinking_expanded_text))
            body = (
                content[len(self._thinking_expanded_text):].lstrip("\n")
                if continued else content)
            if not body.strip():
                return
            header = f"{THINKING_MARK}Thinking（继续）" if continued else (
                f"{THINKING_MARK}Thinking")
            header = self._thinking_text(header)
            if live:
                self._write(REWRITE_LINE + header + "\n")
            else:
                self._write(header + "\n")
            rendered = render_markdown(body, self._color)
            for line in rendered.split("\n"):
                text = f"    {line}" if line else ""
                self._write(
                    f"{DIM}{text}{RESET}\n" if self._color
                    else f"{text}\n")
            self._thinking_summary_shown = True
            self._thinking_expanded_text = content
        finally:
            self._set_role("")

    def expand_thinking(self) -> bool:
        """把最近一轮 thinking 以多行 Markdown 输出；无内容时返回 False。"""
        if self._thinking_expander is not None:
            return self._thinking_expander()
        content = self.thinking_text.strip("\n")
        if not content.strip():
            return False
        if content == self._thinking_expanded_text:
            return True
        self.end_stream()
        continued = bool(
            self._thinking_expanded_text
            and content.startswith(self._thinking_expanded_text)
        )
        if continued:
            content = content[len(self._thinking_expanded_text):].lstrip("\n")
            if not content:
                return True
        header = "✻ Thinking（继续）" if continued else "✻ Thinking"
        self._set_role(ROLE_THINKING)
        try:
            self._write(self._thinking_text(header) + "\n")
            self._write(render_markdown(content, self._color))
            self._ensure_newline()
        finally:
            self._set_role("")
        self._thinking_expanded_text = self.thinking_text.strip("\n")
        return True

    def set_thinking_expander(
        self,
        callback: Optional[Callable[[], bool]],
    ) -> None:
        self._thinking_expander = callback

    def register_tool_renderer(
        self,
        name: str,
        renderer: ToolRenderer,
        *,
        replace: bool = False,
    ) -> None:
        """Register a restricted UI renderer for one tool name."""
        self.tool_renderers.register(name, renderer, replace=replace)

    def _render_tool_result(self, event: ToolCallCompleted) -> None:
        record = self._tool_by_call_id.get(self._tool_key(event.tool_call))
        if record is None:
            record = self._register_tool_call(event.tool_call)
        record.content = self._redact(event.content)
        record.is_error = event.is_error
        record.blocks = event.blocks
        record.data = dict(event.data)
        record.finished_at = time.monotonic()
        context = self._tool_render_context()
        rendered_call = self.tool_renderers.render_call(record, context)
        headers = rendered_call or (
            tool_header_line(
                record,
                mark=self._mark(ASSISTANT_MARK),
                color=self._color,
                bold=BOLD,
                reset=RESET,
                format_arguments=_format_tool_arguments,
                truncate=_truncate_text,
            ),
        )
        rendered_result = self.tool_renderers.render_result(record, context)
        key = self._tool_key(event.tool_call)
        if self._on_tool_block is not None:
            preview, inline, hidden = block_preview_lines(
                record, rendered_result, inline_lines=TOOL_INLINE_LINES,
                width=self._panel_width(), enabled=self._color)
            if self._live_tool_key == key:
                self._write(REWRITE_LINE)
                self._live_tool_key = None
            elif self._live_tool_key is not None and not self._at_line_start:
                self._write(REWRITE_LINE)
            collapsed_footer = (
                self._tool_result_line(
                    record, inline=inline, action="点击展开")
                if record.is_error else ""
            )
            collapsed, expanded = tool_block_lines(
                headers, preview, hidden, collapsed_footer,
                "  ▾ 点击折叠",
                self._tool_expanded_lines(record, compact=True),
            )
            collapsed, expanded = with_shell_timing(record, collapsed, expanded)
            self._on_tool_block(record.index, collapsed, expanded)
            self._at_line_start = True
            return
        if self._live_tool_key == key:
            self._write(REWRITE_LINE + headers[0] + "\n")
            self._live_tool_key = None
        else:
            if self._live_tool_key is not None and not self._at_line_start:
                self._write(REWRITE_LINE)
            self._write(headers[0] + "\n")
        for header in headers[1:]:
            self._write(header + "\n")
        # pi 风格：结果先在阴影块里内联展示前几行，完整内容用 /tool-output
        if rendered_result is None:
            inline = self._tool_inline_block(
                record.index, record.content, TOOL_INLINE_LINES)
        else:
            for line in rendered_result.lines:
                self._write(line + "\n")
            inline = rendered_result.visible_rows
            if rendered_result.hidden_rows > 0:
                self._write(
                    f"  │ … 另有 {rendered_result.hidden_rows} 行"
                    f"（/tool-output {record.index} 展开）\n")
        self._write(self._tool_result_line(record, inline=inline) + "\n")
        if self._on_tool_line is not None:
            self._on_tool_line(record.index)

    def _tool_render_context(self) -> ToolRenderContext:
        return ToolRenderContext(
            color=self._color,
            max_width=self._panel_width(),
            inline_lines=TOOL_INLINE_LINES,
            capabilities=get_capabilities(),
        )

    def _redact(self, text: str) -> str:
        return self._redactor.redact(text) if self._redactor is not None else text

    def _register_tool_call(self, tool_call: ToolCall) -> ToolOutputRecord:
        return register_tool_call(
            self.tool_outputs, self._tool_by_call_id, tool_call)

    def _register_streaming_tool_call(
        self, index: int, call_id: str, name: str,
    ) -> ToolOutputRecord:
        return register_streaming_tool_call(
            self.tool_outputs,
            self._tool_by_call_id,
            self._tool_key_by_index,
            index,
            call_id,
            name,
        )

    def _streaming_tool_record(self, index: int) -> Optional[ToolOutputRecord]:
        return streaming_tool_record(
            self._tool_by_call_id, self._tool_key_by_index, index)

    @staticmethod
    def _tool_key(tool_call: ToolCall) -> str:
        return tool_key(tool_call)

    def _append_tool_output(self, event: ToolOutputDelta) -> Optional[ToolOutputRecord]:
        """缓存增量输出，但绝不自动展开或打印正文。"""
        if not event.text:
            return None
        record = self._tool_by_call_id.get(event.tool_call_id)
        if record is None:
            tool_call = ToolCall(event.tool_call_id, event.tool_name, {})
            record = self._register_tool_call(tool_call)
        record.content += self._redact(event.text)
        lines = [line.strip() for line in record.content.splitlines() if line.strip()]
        if lines:
            record.last_output = _truncate_text(lines[-1], 72)
        return record

    def _tool_status(self, record: ToolOutputRecord) -> str:
        return tool_status(
            record,
            color=self._color,
            green=GREEN,
            red=RED,
            cyan=CYAN,
            reset=RESET,
        )

    def _find_tool_output(self, selector: str) -> Optional[ToolOutputRecord]:
        return find_tool_output(self.tool_outputs, selector)

    def list_tool_outputs(self) -> bool:
        """列出本轮会话可展开的工具输出。"""
        if not self.tool_outputs:
            return False
        self.end_stream()
        self._write("  工具输出列表（默认折叠）:\n")
        for record in self.tool_outputs:
            status = self._tool_status(record)
            content = record.content
            line_count = len(content.splitlines()) if content else 0
            char_count = len(content)
            state = "已展开" if record.expanded else "已折叠"
            self._write(
                f"    #{record.index} {record.tool_call.name} {status} · "
                f"{line_count} 行 / {char_count} 字符 · {state}\n")
        self._write("  使用 /tool-output <编号> 或 /tool-output last 展开。\n")
        return True

    def expand_tool_output(self, selector: str = "last") -> bool:
        """展开/折叠指定工具输出；selector 支持编号、#编号、last。"""
        if self._tool_output_toggler is not None:
            state = self._tool_output_toggler(selector)
            if state is None:
                return False
            record = self._find_tool_output(selector)
            if record is not None:
                record.expanded = bool(state)
            return True
        record = self._find_tool_output(selector)
        if record is None:
            return False
        self.end_stream()
        record.expanded = True
        status = self._tool_status(record)
        self._write(
            f"  {self._mark(RESULT_MARK)}{status} {record.tool_call.name} "
            f"#{record.index} · 工具输出\n")
        for line in self._tool_expanded_lines(record):
            self._panel_line(line)
        return True

    def set_tool_output_toggler(
        self,
        callback: Optional[Callable[[str], bool | None]],
    ) -> None:
        self._tool_output_toggler = callback

    def _tool_expanded_lines(
        self, record: ToolOutputRecord, *, compact: bool = False,
    ) -> list[str]:
        return expanded_panel_lines(
            record,
            width=self._panel_width(),
            color=self._color,
            colorize_diff=colorize_diff,
            limit_lines=TOOL_OUTPUT_EXPANDED_LINES,
            limit_chars=TOOL_OUTPUT_EXPANDED_CHARS,
            compact=compact,
        )

    def clear_tool_outputs(self) -> None:
        self.tool_outputs.clear()
        self._tool_by_call_id.clear()
        self._tool_key_by_index.clear()
        self._live_tool_key = None

    def _tool_result_line(
        self,
        record: ToolOutputRecord,
        *,
        inline: int = 0,
        action: Optional[str] = None,
        expanded: bool = False,
    ) -> str:
        status = self._tool_status(record)
        if action is None:
            action = (
                f"点击或 /tool-output {record.index} 展开"
                if self._tool_lines_clickable
                else f"/tool-output {record.index} 展开"
            )
        return tool_result_line(
            record,
            status=f"{self._mark(RESULT_MARK)}{status}",
            action=action,
            inline=inline,
            expanded=expanded,
            now=time.monotonic(),
            format_arguments=_format_tool_arguments,
            truncate=_truncate_text,
        )

    def _start_live_tool_line(self, record: ToolOutputRecord) -> None:
        key = self._tool_key(record.tool_call)
        if self._live_tool_key is None:
            self._live_tool_key = key
            record.execution_started = True
            self._write(self._running_line(record))
            return
        if self._live_tool_key != key:
            self._live_tool_key = key
            record.execution_started = True
            prefix = REWRITE_LINE if not self._at_line_start else ""
            self._write(prefix + self._running_line(record))
            return
        record.execution_started = True
        self._live_tool_key = self._tool_key(record.tool_call)
        self._write(REWRITE_LINE + self._running_line(record))

    def _refresh_live_tool_line(self, record: ToolOutputRecord) -> None:
        if self._live_tool_key != self._tool_key(record.tool_call):
            return
        self._write(REWRITE_LINE + self._running_line(record))

    def _running_line(self, record: ToolOutputRecord) -> str:
        return tool_running_line(
            record,
            self._mark(ASSISTANT_MARK),
            _format_tool_arguments,
            _truncate_text,
        )

    def _finish_live_tool_line(self) -> None:
        if self._live_tool_key is None: return
        record = next(
            (
                item for item in self.tool_outputs
                if self._tool_key(item.tool_call) == self._live_tool_key
            ),
            None,
        )
        if record is not None:
            if record.tool_call.name == "ask_user": self._write(REWRITE_LINE); self._live_tool_key = None; return
            if not record.execution_started:
                self._ensure_newline()
                self._live_tool_key = None
                return
            record.finished_at = record.finished_at or time.monotonic()
            self._write(REWRITE_LINE + self._tool_result_line(record) + "\n")
            if self._on_tool_line is not None:
                self._on_tool_line(record.index)
        else:
            self._write("\n")
        self._live_tool_key = None

    def _pause_live_tool_line(self) -> None:
        if self._live_tool_key is None:
            return
        self._ensure_newline()
        self._live_tool_key = None
