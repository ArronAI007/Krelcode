"""事件渲染器：EventBus 的旁路订阅者，负责流式输出与上色。

内核不知道渲染器的存在；渲染器只消费事件。
write/color 均可注入，测试无需真实终端。
"""

from __future__ import annotations

import json
import os
import re
import sys
import textwrap
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Dict, Mapping, Optional

from ..core.redact import SecretRedactor
from ..core.messages import ToolCall
from .terminal_markdown import MarkdownStream, render_markdown
from ..core.events import ErrorOccurred, HookTriggered, LLMStreamDelta, LLMThinkingDelta, PermissionDenied, PlanUpdated, QueryPhaseChanged, RunFinished, RunStarted, SubagentFinished, SubagentSpawned, SubagentStateChanged, ToolCallCompleted, ToolCallStarted, ToolOutputDelta, ToolProgress, UserInputRequested, UserInputResolved, UserSteered
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import ContextAssembled, ContextCompressed, ContextMicrocompacted

GREEN = "\x1b[32m"
RED = "\x1b[31m"
CYAN = "\x1b[36m"
HERMES_GOLD = "\x1b[38;2;255;215;0m"
HERMES_AMBER = "\x1b[38;2;255;191;0m"
HERMES_BRONZE = "\x1b[38;2;205;127;50m"
HERMES_GOLD_256 = "\x1b[38;5;220m"
HERMES_AMBER_256 = "\x1b[38;5;214m"
HERMES_BRONZE_256 = "\x1b[38;5;173m"
DIM = "\x1b[2m"
BOLD = "\x1b[1m"
RESET = "\x1b[0m"
TOOL_PANEL_BG = "\x1b[48;5;236m"
TOOL_PANEL_FG = "\x1b[38;5;252m"

# Claude Code / Hermes 风格的行首标记：⏺ 助手动作、⎿ 工具结果、✻ 思考
ASSISTANT_MARK = "⏺ "
RESULT_MARK = "⎿ "
THINKING_MARK = "✻ "
#: pi 风格：思考中的实时指示是一行暗色 ``Thinking...``
THINKING_LIVE = "Thinking..."
THINKING_COLLAPSED = f"{THINKING_MARK}模型思考完成 · /thinking 展开"
THINKING_COLLAPSED_CLICKABLE = f"{THINKING_MARK}模型思考完成 · 点击展开"

TOOL_ARGUMENT_INLINE_LIMIT = 100
TOOL_ARGUMENT_PREVIEW_LINES = 8
TOOL_ARGUMENT_PREVIEW_CHARS = 1200
TOOL_OUTPUT_EXPANDED_LINES = 120
TOOL_OUTPUT_EXPANDED_CHARS = 12_000
#: 工具结果默认内联展示的行数（pi 风格：先给几行，完整看 /tool-output）
TOOL_INLINE_LINES = 8
TOOL_OUTPUT_DISPLAY_WIDTH = 120
TOOL_PANEL_WIDTH = 78
#: 工具块宽度跟随终端（pi 的结果块是整宽的）；夹在 [40, 120] 防极端宽度
TOOL_PANEL_MIN_WIDTH = 40
TOOL_PANEL_MAX_WIDTH = 120
TOOL_OUTPUT_INDENT = "    "
REWRITE_LINE = "\r\x1b[2K"


@dataclass
class ToolOutputRecord:
    """UI 层工具输出记录；正文默认折叠，按编号手动展开。"""

    index: int
    tool_call: ToolCall
    content: str = ""
    is_error: Optional[bool] = None
    expanded: bool = False
    started_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    progress: str = ""
    last_output: str = ""


def auto_color() -> bool:
    """tty 且未设置 NO_COLOR 时才上色。"""
    return bool(sys.stdout.isatty()) and not os.environ.get("NO_COLOR")


def colorize_diff(text: str, enabled: bool = True) -> str:
    """unified diff 上色：+绿 -红 @@青。"""
    if not enabled:
        return text
    out = []
    for line in text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            out.append(DIM + line + RESET)
        elif line.startswith("+"):
            out.append(GREEN + line + RESET)
        elif line.startswith("-"):
            out.append(RED + line + RESET)
        elif line.startswith("@@"):
            out.append(CYAN + line + RESET)
        else:
            out.append(line)
    return "\n".join(out)


def colorize_markdown(text: str, enabled: bool = True) -> str:
    """Compatibility wrapper around the terminal Markdown renderer."""
    return render_markdown(text, enabled)


def _default_write(s: str) -> None:
    sys.stdout.write(s)
    sys.stdout.flush()


def _format_json_value(value: object) -> str:
    """用 JSON 风格显示工具参数；非 JSON 值回退到 repr。"""
    try:
        return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))
    except (TypeError, ValueError):
        return repr(value)


def _clip_preview(
    text: str,
    max_lines: int,
    max_chars: int,
    label: str,
) -> str:
    """按行和字符双重上限裁剪预览，明确标记被省略的内容。"""
    normalized = text.rstrip("\n")
    lines = normalized.splitlines()
    if not lines:
        return "（空）"
    clipped_lines = lines[:max_lines]
    clipped = "\n".join(clipped_lines)
    truncated = len(lines) > max_lines
    if len(clipped) > max_chars:
        clipped = clipped[:max_chars].rstrip()
        truncated = True
    if truncated:
        clipped += f"\n…（{label}已截断，共 {len(lines)} 行 / {len(normalized)} 字符）"
    return clipped


def _wrap_tool_content(text: str, width: int = TOOL_OUTPUT_DISPLAY_WIDTH) -> list[str]:
    """只对超宽物理行硬换行，保留原行边界和全部空白。"""
    lines = []
    for line in text.splitlines() or [""]:
        if not line:
            lines.append("")
            continue
        lines.extend(line[start:start + width] for start in range(0, len(line), width))
    return lines


def _truncate_text(text: str, limit: int) -> str:
    plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
    printable = "".join(
        char for char in plain
        if char.isprintable() or char == "\t"
    )
    if len(printable) <= limit:
        return printable
    return printable[:max(0, limit - 1)] + "…"


def _visible_width(text: str) -> int:
    """终端可见宽度；忽略 ANSI，CJK 宽字符按 2 列计算。"""
    plain = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in plain)


def _format_tool_arguments(arguments: Mapping[str, object]) -> str:
    """短参数用近似 Python 调用语法；长参数和多行文本展开并缩进。"""
    if not arguments:
        return ""
    inline = ", ".join(
        f"{key}={_format_json_value(value)}"
        for key, value in arguments.items()
    )
    has_multiline = any(
        isinstance(value, str) and "\n" in value
        for value in arguments.values()
    )
    if not has_multiline and len(inline) <= TOOL_ARGUMENT_INLINE_LIMIT:
        return inline

    lines = []
    for key, value in arguments.items():
        if isinstance(value, str) and "\n" in value:
            lines.append(f"{key}:")
            preview = _clip_preview(
                value,
                TOOL_ARGUMENT_PREVIEW_LINES,
                TOOL_ARGUMENT_PREVIEW_CHARS,
                "参数",
            )
            lines.extend(f"  {line}" for line in preview.splitlines())
            continue
        rendered = f"{key}={_format_json_value(value)}"
        lines.extend(textwrap.wrap(
            rendered,
            width=TOOL_ARGUMENT_INLINE_LIMIT - 8,
            subsequent_indent="    ",
            break_long_words=True,
            break_on_hyphens=False,
        ) or [rendered])
    return "\n".join(lines)


class StreamRenderer:
    """把事件流渲染到终端：LLM 文本增量流式打印，工具活动打状态行。"""

    def __init__(
        self,
        write: Optional[Callable[[str], None]] = None,
        color: Optional[bool] = None,
        redactor: Optional[SecretRedactor] = None,
        on_tool_line: Optional[Callable[[int], None]] = None,
        on_thinking_line: Optional[Callable[[], None]] = None,
        on_thinking_delta: Optional[Callable[[str], None]] = None,
        tool_lines_clickable: bool = False,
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
        self._on_thinking_line = on_thinking_line
        self._on_thinking_delta = on_thinking_delta
        self._thinking_expander: Optional[Callable[[], bool]] = None
        self._tool_lines_clickable = tool_lines_clickable
        self._markdown = MarkdownStream(enabled=self._color)
        # 仅 UI 层保留最近一轮完整 thinking；绝不写入 AgentLoop.history。
        self.thinking_text = ""
        self._thinking_expanded_text = ""
        self.tool_outputs: list[ToolOutputRecord] = []
        self._tool_by_call_id: Dict[str, ToolOutputRecord] = {}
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
    def _mark(self, mark: str) -> str:
        return f"{CYAN}{mark}{RESET}" if self._color else mark

    def __call__(self, event: AgentEvent) -> None:
        if isinstance(event, RunStarted):
            # 新一轮开始前清空缓存；上一轮的 thinking 在 idle 期间仍可展开。
            self._finish_live_tool_line()
            self._end_thinking()
            self._end_stream_only()
            self.thinking_text = ""
            self._thinking_expanded_text = ""
            self._thinking_summary_shown = False
            self._markdown.reset()
            # 工具调用 ID 只在单轮内保证唯一；新轮次必须重新映射，
            # 否则常见的 "c1" 会错误复用上一轮输出。
            self._tool_by_call_id.clear()
            return
        if isinstance(event, LLMThinkingDelta):
            if not event.text:
                return
            if not self._thinking:
                self._end_stream_only()
                if self.thinking_text:
                    self.thinking_text = self.thinking_text.rstrip("\n") + "\n\n"
                self._thinking = True
                if not self._thinking_summary_shown:
                    self._thinking_line_live = True
                    line = f"{DIM}{THINKING_LIVE}{RESET}" if self._color else THINKING_LIVE
                    self._write(line)
            # 默认不输出 reasoning 正文；只缓存原始 Markdown，等待 /thinking。
            self.thinking_text += event.text
            if self._on_thinking_delta is not None:
                self._on_thinking_delta(event.text)
            return
        # 任何非思考事件：先把本轮折叠状态收束为一行。
        self._end_thinking()
        if isinstance(event, LLMStreamDelta):
            self._finish_live_tool_line()
            if not self._streaming:
                self._write(self._mark(ASSISTANT_MARK))
                self._streaming = True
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
            preview = event.text if len(event.text) <= 60 else event.text[:60] + "…"
            self._write(f"  {self._mark(RESULT_MARK)}插话已注入: {preview}\n")
        elif isinstance(event, SubagentSpawned):
            self._finish_live_tool_line()
            self.end_stream()
            task = event.task if len(event.task) <= 60 else event.task[:60] + "…"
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
            else:
                # 未经流式的最终文本（如 max_steps/卡死中止的系统消息）
                rendered = render_markdown(event.final_text, self._color)
                self._write(f"{self._mark(ASSISTANT_MARK)}{rendered}")
                self._ensure_newline()

    def end_stream(self) -> None:
        """结束当前流式行（工具活动插入前调用）。"""
        self._end_thinking()
        self._end_stream_only()

    def _end_stream_only(self) -> None:
        if self._streaming:
            tail = self._markdown.finish()
            if tail:
                self._write(tail)
            self._ensure_newline()
            self._markdown.reset()
            self._streaming = False

    def _end_thinking(self) -> None:
        if not self._thinking:
            return
        self._thinking = False
        live = self._thinking_line_live
        self._thinking_line_live = False
        content = self.thinking_text.strip("\n")
        if not content.strip():
            return
        if self._on_thinking_line is not None:
            # 全屏页：surface 会把这一行替换成可折叠的 Thinking 块（默认展开）
            if self._thinking_summary_shown:
                return
            clickable = self._tool_lines_clickable
            summary = (
                THINKING_COLLAPSED_CLICKABLE if clickable else THINKING_COLLAPSED
            )
            if self._color:
                summary = f"{DIM}{summary}{RESET}"
            if live:
                self._write(REWRITE_LINE + summary + "\n")
            else:
                self._write(summary + "\n")
            self._thinking_summary_shown = True
            self._on_thinking_line()
            return
        # 原生模式：直接内联展示推理正文（pi 的 hideThinkingBlock=false 语义）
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
        if self._color:
            header = f"{DIM}{header}{RESET}"
        if live:
            self._write(REWRITE_LINE + header + "\n")
        else:
            self._write(header + "\n")
        rendered = render_markdown(body, self._color)
        for line in rendered.split("\n"):
            text = f"    {line}" if line else ""
            self._write(f"{DIM}{text}{RESET}\n" if self._color else f"{text}\n")
        self._thinking_summary_shown = True
        self._thinking_expanded_text = content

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
        if self._color:
            header = f"{DIM}{header}{RESET}"
        self._write(header + "\n")
        self._write(render_markdown(content, self._color))
        self._ensure_newline()
        self._thinking_expanded_text = self.thinking_text.strip("\n")
        return True

    def set_thinking_expander(
        self,
        callback: Optional[Callable[[], bool]],
    ) -> None:
        self._thinking_expander = callback

    def _render_tool_result(self, event: ToolCallCompleted) -> None:
        record = self._tool_by_call_id.get(self._tool_key(event.tool_call))
        if record is None:
            record = self._register_tool_call(event.tool_call)
        record.content = self._redact(event.content)
        record.is_error = event.is_error
        record.finished_at = time.monotonic()
        header = self._tool_header_line(record)
        if self._live_tool_key == self._tool_key(event.tool_call):
            self._write(REWRITE_LINE + header + "\n")
            self._live_tool_key = None
        else:
            self._write(header + "\n")
        # pi 风格：结果先在阴影块里内联展示前几行，完整内容用 /tool-output
        inline = self._tool_inline_block(record)
        self._write(self._tool_result_line(record, inline=inline) + "\n")
        if self._on_tool_line is not None:
            self._on_tool_line(record.index)

    def _tool_header_line(self, record: ToolOutputRecord) -> str:
        """工具调用头：shell 类用 pi 的 ``$ command``，其余保留 ⏺ 标记。"""
        arguments = record.tool_call.arguments
        command = arguments.get("command")
        if record.tool_call.name in {"run_command", "bash", "shell", "exec"} and (
                isinstance(command, str) and command.strip()):
            text = f"  $ {' '.join(command.split())}"
            timeout = arguments.get("timeout")
            if isinstance(timeout, (int, float)) and timeout > 0:
                text = f"{text} ({int(timeout)}s)"
            return f"{BOLD}{text}{RESET}" if self._color else text
        summary = self._tool_summary(record)
        goal = (
            f"{record.tool_call.name} #{record.index} · {summary}"
            if summary else f"{record.tool_call.name} #{record.index}"
        )
        return f"  {self._mark(ASSISTANT_MARK)}{goal}"

    def _tool_inline_block(self, record: ToolOutputRecord) -> int:
        """把前几行输出画进阴影块（pi 的工具结果块）；返回展示的行数。"""
        if not record.content.strip():
            return 0
        lines = _wrap_tool_content(record.content)
        shown = lines[:TOOL_INLINE_LINES]
        for line in shown:
            self._panel_line(f"  │ {line}")
        hidden = len(lines) - len(shown)
        if hidden > 0:
            self._panel_line(
                f"  │ … 另有 {hidden} 行（/tool-output {record.index} 展开）")
        return len(shown)

    def _redact(self, text: str) -> str:
        return self._redactor.redact(text) if self._redactor is not None else text

    def _register_tool_call(self, tool_call: ToolCall) -> ToolOutputRecord:
        key = self._tool_key(tool_call)
        existing = self._tool_by_call_id.get(key)
        if existing is not None:
            return existing
        record = ToolOutputRecord(index=len(self.tool_outputs) + 1, tool_call=tool_call)
        self.tool_outputs.append(record)
        self._tool_by_call_id[key] = record
        return record

    @staticmethod
    def _tool_key(tool_call: ToolCall) -> str:
        return tool_call.id or f"object:{id(tool_call)}"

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
        if record.is_error is None:
            symbol = "…"
        else:
            symbol = "✗" if record.is_error else "✓"
        if not self._color:
            return symbol
        color = RED if record.is_error else (CYAN if record.is_error is None else GREEN)
        return f"{color}{symbol}{RESET}"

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
            padding = max(0, self._panel_width() - _visible_width(text))
            if padding:
                if RESET in text:
                    self._write(f"{RESET}{TOOL_PANEL_BG}{TOOL_PANEL_FG}")
                self._write(" " * padding)
            self._write(RESET + "\n")
        else:
            self._write(text + "\n")

    def _find_tool_output(self, selector: str) -> Optional[ToolOutputRecord]:
        if not self.tool_outputs:
            return None
        value = selector.strip().lstrip("#")
        if value in ("", "last", "latest"):
            return self.tool_outputs[-1]
        try:
            index = int(value)
        except ValueError:
            return None
        return next((r for r in self.tool_outputs if r.index == index), None)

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
        """展开指定工具输出；selector 支持编号、#编号、last。"""
        record = self._find_tool_output(selector)
        if record is None:
            return False
        self.end_stream()
        record.expanded = True
        status = self._tool_status(record)
        self._write(
            f"  {self._mark(RESULT_MARK)}{status} {record.tool_call.name} "
            f"#{record.index} · 工具输出\n")
        header_prefix = f"  ┌─ Tool output #{record.index} · {record.tool_call.name} "
        header = header_prefix + "─" * max(3, self._panel_width() - len(header_prefix))
        self._panel_line(header)
        if record.tool_call.arguments:
            self._panel_line("  │ Arguments")
            arguments = _clip_preview(
                _format_tool_arguments(record.tool_call.arguments),
                TOOL_ARGUMENT_PREVIEW_LINES,
                TOOL_ARGUMENT_PREVIEW_CHARS,
                "参数",
            )
            for line in _wrap_tool_content(arguments):
                self._panel_line(f"  │ {line}")
            self._panel_line("  ├" + "─" * (self._panel_width() - 3))
        if not record.content.strip():
            content = "（无输出）"
        else:
            content = _clip_preview(
                record.content,
                TOOL_OUTPUT_EXPANDED_LINES,
                TOOL_OUTPUT_EXPANDED_CHARS,
                "工具输出",
            )
        if not record.is_error and record.tool_call.name == "edit_file":
            content = colorize_diff(content, self._color)
        for line in _wrap_tool_content(content):
            self._panel_line(f"  │ {line}")
        self._panel_line("  └" + "─" * (self._panel_width() - 3))
        return True

    def clear_tool_outputs(self) -> None:
        self.tool_outputs.clear()
        self._tool_by_call_id.clear()
        self._live_tool_key = None

    @staticmethod
    def _tool_summary(record: ToolOutputRecord) -> str:
        arguments = record.tool_call.arguments
        summary = ""
        for key in ("command", "path", "pattern", "query", "task"):
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                summary = " ".join(value.split())
                break
        if not summary and arguments:
            summary = " ".join(_format_tool_arguments(arguments).split())
        return _truncate_text(summary, 72)

    @classmethod
    def _tool_goal(cls, record: ToolOutputRecord) -> str:
        summary = cls._tool_summary(record)
        return f"{record.tool_call.name} · {summary}" if summary else record.tool_call.name

    def _tool_running_line(self, record: ToolOutputRecord) -> str:
        details = [self._tool_goal(record)]
        if record.progress:
            details.append(record.progress)
        if record.last_output:
            details.append(record.last_output)
        return (
            f"  {self._mark(ASSISTANT_MARK)}"
            + " · ".join(details)
        )

    def _tool_result_line(
        self, record: ToolOutputRecord, *, inline: int = 0,
    ) -> str:
        status = self._tool_status(record)
        line_count = len(record.content.splitlines()) if record.content else 0
        char_count = len(record.content)
        detail = f"{line_count} 行 / {char_count} 字符" if record.content else "无输出"
        elapsed = max(
            0.0,
            (record.finished_at or time.monotonic()) - record.started_at,
        )
        summary = self._tool_summary(record)
        goal = (
            f"{record.tool_call.name} #{record.index} · {summary}"
            if summary else f"{record.tool_call.name} #{record.index}"
        )
        action = (
            f"点击或 /tool-output {record.index} 展开"
            if self._tool_lines_clickable
            else f"/tool-output {record.index} 展开"
        )
        if inline:
            tail = f"内联 {inline} 行 · 完整内容 {action}"
        elif record.content.strip():
            tail = f"输出已折叠（{action}）"
        else:
            tail = "无输出"
        return (
            f"  {self._mark(RESULT_MARK)}{status} "
            f"{goal}"
            f" · {elapsed:.1f}s · {detail} · {tail}"
        )

    def _start_live_tool_line(self, record: ToolOutputRecord) -> None:
        self._finish_live_tool_line()
        self._live_tool_key = self._tool_key(record.tool_call)
        self._write(self._tool_running_line(record))

    def _refresh_live_tool_line(self, record: ToolOutputRecord) -> None:
        if self._live_tool_key != self._tool_key(record.tool_call):
            return
        self._write(REWRITE_LINE + self._tool_running_line(record))

    def _finish_live_tool_line(self) -> None:
        if self._live_tool_key is None:
            return
        record = next(
            (
                item for item in self.tool_outputs
                if self._tool_key(item.tool_call) == self._live_tool_key
            ),
            None,
        )
        if record is not None:
            record.finished_at = record.finished_at or time.monotonic()
            self._write(REWRITE_LINE + self._tool_result_line(record) + "\n")
            if self._on_tool_line is not None:
                self._on_tool_line(record.index)
        else:
            self._write("\n")
        self._live_tool_key = None
