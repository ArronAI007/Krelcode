"""Small pure helpers shared by tool execution."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Callable

from krelcode.core.messages import ToolCall
from krelcode.core.textutil import truncate_middle


def call_signature(tool_call: ToolCall) -> str:
    try:
        args = json.dumps(
            tool_call.arguments, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        args = repr(tool_call.arguments)
    if len(args) > 200:
        args = args[:200] + "…"
    return f"{tool_call.name}({args})"


def redact_json(
    value: object,
    redact: Callable[[str], str],
) -> object:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_json(item, redact) for item in value]
    if isinstance(value, dict):
        return {
            str(redact(str(key))): redact_json(item, redact)
            for key, item in value.items()
        }
    return value


def persisted_output_path(content: str) -> str:
    match = re.search(r"全文已存盘:\s*([^\]\n]+)", content or "")
    return match.group(1).strip()[:1_000] if match else ""


def persist_tool_output(
    tool_call: ToolCall,
    content: str,
    *,
    workspace_root: Path,
    inline_limit: int,
    history_size: int,
) -> str:
    if len(content) <= inline_limit:
        return content
    try:
        out_dir = workspace_root / ".krelcode" / "tool_outputs"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_name = "".join(
            item if item.isalnum() or item in "-_" else "_"
            for item in tool_call.name
        )
        call_id = tool_call.id or f"call{history_size}"
        path = out_dir / f"{safe_name}_{call_id}.txt"
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        return truncate_middle(content, inline_limit) + (
            f"\n[注意: 输出落盘失败({exc})，已就地截断]")
    return (
        truncate_middle(content, inline_limit)
        + f"\n[输出过长（{len(content)} 字符），全文已存盘: {path}]"
    )


__all__ = [
    "call_signature",
    "persist_tool_output",
    "persisted_output_path",
    "redact_json",
]
