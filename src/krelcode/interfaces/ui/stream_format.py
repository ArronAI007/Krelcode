"""Mutable stream-tool records and PI-style line formatting."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Mapping, Optional

from krelcode.core.messages import ToolCall, ToolResultBlock
from krelcode.core.redact import SecretRedactor
from .terminal_markdown import render_markdown


@dataclass
class ToolOutputRecord:
    """UI layer record for one streamed or executed tool call."""

    index: int
    tool_call: ToolCall
    content: str = ""
    is_error: Optional[bool] = None
    expanded: bool = False
    started_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    progress: str = ""
    last_output: str = ""
    argument_stream: str = ""
    execution_started: bool = False
    blocks: tuple[ToolResultBlock, ...] = ()
    data: dict[str, object] = field(default_factory=dict)


def tool_key(tool_call: ToolCall) -> str:
    return tool_call.id or f"object:{id(tool_call)}"


def register_tool_call(
    records: list[ToolOutputRecord],
    by_call_id: dict[str, ToolOutputRecord],
    tool_call: ToolCall,
) -> ToolOutputRecord:
    key = tool_key(tool_call)
    existing = by_call_id.get(key)
    if existing is not None:
        existing.tool_call = tool_call
        return existing
    record = ToolOutputRecord(index=len(records) + 1, tool_call=tool_call)
    records.append(record)
    by_call_id[key] = record
    return record


def register_streaming_tool_call(
    records: list[ToolOutputRecord],
    by_call_id: dict[str, ToolOutputRecord],
    key_by_index: dict[int, str],
    index: int,
    call_id: str,
    name: str,
) -> ToolOutputRecord:
    key = call_id or f"stream:{index}"
    key_by_index[index] = key
    existing = by_call_id.get(key)
    if existing is not None:
        existing.tool_call = ToolCall(
            call_id or existing.tool_call.id,
            name or existing.tool_call.name,
            existing.tool_call.arguments,
        )
        return existing
    record = ToolOutputRecord(
        index=len(records) + 1,
        tool_call=ToolCall(call_id or key, name, {}),
    )
    records.append(record)
    by_call_id[key] = record
    return record


def streaming_tool_record(
    by_call_id: dict[str, ToolOutputRecord],
    key_by_index: dict[int, str],
    index: int,
) -> Optional[ToolOutputRecord]:
    key = key_by_index.get(index)
    return by_call_id.get(key) if key is not None else None


def tool_summary(
    record: ToolOutputRecord,
    format_arguments: Callable[[Mapping[str, object]], str],
) -> str:
    arguments = record.tool_call.arguments
    summary = ""
    for key in ("command", "path", "pattern", "query", "task"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            summary = " ".join(value.split())
            break
    if not summary and arguments:
        summary = " ".join(format_arguments(arguments).split())
    return summary


def tool_goal(
    record: ToolOutputRecord,
    format_arguments: Callable[[Mapping[str, object]], str],
    truncate: Callable[[str, int], str],
) -> str:
    summary = truncate(tool_summary(record, format_arguments), 72)
    return f"{record.tool_call.name} · {summary}" if summary else record.tool_call.name


def tool_running_line(
    record: ToolOutputRecord,
    mark: str,
    format_arguments: Callable[[Mapping[str, object]], str],
    truncate: Callable[[str, int], str],
) -> str:
    details = [tool_goal(record, format_arguments, truncate)]
    if record.progress and record.progress != "开始执行":
        details.append(record.progress)
    if record.last_output:
        details.append(record.last_output)
    return f"  {mark}" + " · ".join(details)


def _partial_string_arg(raw: str, key: str) -> str:
    marker = f'"{key}"'
    start = raw.find(marker)
    if start < 0:
        return ""
    colon = raw.find(":", start + len(marker))
    if colon < 0:
        return ""
    quote = raw.find('"', colon + 1)
    if quote < 0:
        return ""
    end = raw.find('"', quote + 1)
    if end < 0:
        end = min(len(raw), quote + 1 + 120)
    return raw[quote + 1:end]


def tool_preview_line(
    record: ToolOutputRecord,
    mark: str,
    truncate: Callable[[str, int], str],
) -> str:
    raw = record.argument_stream
    if record.tool_call.name in {"write_file", "edit_file"} and raw:
        path = _partial_string_arg(raw[:4000], "path") or "文件"
        tail = raw[-240:]
        tail = (
            tail.replace("\\n", " ")
            .replace("\\r", " ")
            .replace('\\"', '"')
            .replace("\\\\", "\\")
        )
        tail = " ".join(tail.split())
        detail = f"{path} · 已生成 {len(raw)} 字符"
        if tail:
            detail += f" · {truncate(tail[-80:], 80)}"
        return f"  {mark}{record.tool_call.name} · {detail}"
    preview = " ".join(raw[:300].split())
    detail = f"参数 {truncate(preview, 100)}" if preview else "参数生成中"
    return f"  {mark}{record.tool_call.name} · {detail}"


def tool_header_line(
    record: ToolOutputRecord,
    *,
    mark: str,
    color: bool,
    bold: str,
    reset: str,
    format_arguments: Callable[[Mapping[str, object]], str],
    truncate: Callable[[str, int], str],
) -> str:
    arguments = record.tool_call.arguments
    command = arguments.get("command")
    if record.tool_call.name in {"run_command", "bash", "shell", "exec"} and (
            isinstance(command, str) and command.strip()):
        text = f"  $ {' '.join(command.split())}"
        timeout = arguments.get("timeout")
        if isinstance(timeout, (int, float)) and timeout > 0:
            text = f"{text} ({int(timeout)}s)"
        return f"{bold}{text}{reset}" if color else text
    summary = truncate(tool_summary(record, format_arguments), 72)
    goal = (
        f"{record.tool_call.name} #{record.index} · {summary}"
        if summary else f"{record.tool_call.name} #{record.index}"
    )
    return f"  {mark}{goal}"


def tool_status(
    record: ToolOutputRecord,
    *,
    color: bool,
    green: str,
    red: str,
    cyan: str,
    reset: str,
) -> str:
    if record.is_error is None:
        symbol = "…"
    else:
        symbol = "✗" if record.is_error else "✓"
    if not color:
        return symbol
    tone = red if record.is_error else (cyan if record.is_error is None else green)
    return f"{tone}{symbol}{reset}"


def tool_result_line(
    record: ToolOutputRecord,
    *,
    status: str,
    action: str,
    inline: int,
    now: float,
    format_arguments: Callable[[Mapping[str, object]], str],
    truncate: Callable[[str, int], str],
    expanded: bool = False,
) -> str:
    line_count = len(record.content.splitlines()) if record.content else 0
    char_count = len(record.content)
    detail = f"{line_count} 行 / {char_count} 字符" if record.content else "无输出"
    elapsed = max(0.0, (record.finished_at or now) - record.started_at)
    summary = truncate(tool_summary(record, format_arguments), 72)
    goal = (
        f"{record.tool_call.name} #{record.index} · {summary}"
        if summary else f"{record.tool_call.name} #{record.index}"
    )
    if action in {"点击展开", "点击折叠"}:
        return f"  {status} {goal} · {elapsed:.1f}s · {action}"
    if expanded:
        tail = f"完整内容已展开（{action}）"
    elif inline:
        tail = f"内联 {inline} 行 · 完整内容 {action}"
    elif record.content.strip():
        tail = f"输出已折叠（{action}）"
    else:
        return f"  {status} {goal} · {elapsed:.1f}s · 无输出"
    return (
        f"  {status} {goal}"
        f" · {elapsed:.1f}s · {detail} · {tail}"
    )


def find_tool_output(
    records: list[ToolOutputRecord],
    selector: str,
) -> Optional[ToolOutputRecord]:
    if not records:
        return None
    value = selector.strip().lstrip("#")
    if value in ("", "last", "latest"):
        return records[-1]
    try:
        index = int(value)
    except ValueError:
        return None
    return next((record for record in records if record.index == index), None)


def reconcile_stream_text(
    final_text: str,
    *,
    color: bool,
    mark: str,
    redactor: Optional[SecretRedactor],
) -> str:
    if not final_text:
        return ""
    rendered = mark + render_markdown(final_text, color)
    if not rendered.endswith("\n"):
        rendered += "\n"
    return redactor.redact(rendered) if redactor is not None else rendered


__all__ = [
    "ToolOutputRecord",
    "find_tool_output",
    "reconcile_stream_text",
    "register_streaming_tool_call",
    "register_tool_call",
    "streaming_tool_record",
    "tool_key",
    "tool_header_line",
    "tool_preview_line",
    "tool_result_line",
    "tool_running_line",
    "tool_status",
    "tool_summary",
]
