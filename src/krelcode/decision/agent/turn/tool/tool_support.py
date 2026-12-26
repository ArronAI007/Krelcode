"""Small pure helpers shared by tool execution."""

from __future__ import annotations

from krelcode.core.layout import WorkspaceLayout
import hashlib
import json
import re
from pathlib import Path
from typing import Callable, cast

from krelcode.core.messages import ToolCall
from krelcode.core.textutil import truncate_middle
from krelcode.contracts.tool_execution import (
    ActionResultStatus,
    ToolExecutionResult,
)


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


def build_tool_execution_facts(
    result: ToolExecutionResult,
    redact: Callable[[str], str] | None = None,
) -> dict[str, object]:
    environment = dict(result.environment)
    cost = dict(result.cost)
    if redact is not None:
        environment = cast(
            dict[str, object], redact_json(environment, redact))
        cost = cast(dict[str, object], redact_json(cost, redact))
    evidence = dict(result.evidence)
    ended_at = float(result.ended_at or 0.0)
    started_at = float(result.started_at or 0.0)
    return {
        "action_id": str(result.action_id or ""),
        "runtime": result.runtime.value,
        "status": ActionResultStatus(result.status).value,
        "error_category": str(
            result.error_category
            or result.diagnostics.get("error_kind")
            or ""),
        "retryable": bool(result.retryable),
        "side_effect_observed": bool(result.side_effect_observed),
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_ms": (
            max(0.0, (ended_at - started_at) * 1000.0)
            if started_at and ended_at else 0.0
        ),
        "executed_actor": str(result.executed_actor or ""),
        "environment": environment,
        "capability_version": str(result.capability_version or ""),
        "raw_result_ref": str(result.raw_result_ref or ""),
        "logs_ref": str(result.logs_ref or ""),
        "artifact_refs": list(result.artifact_refs),
        "evidence_digest": hashlib.sha256(json.dumps(
            evidence,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest(),
        "evidence_keys": sorted(str(key) for key in evidence),
        "cost": cost,
    }


def _safe_call_id(value: object, history_size: int) -> str:
    """Keep provider call ids from becoming path components."""
    raw = str(value or "").strip()
    safe = "".join(
        char for char in raw
        if char.isalnum() or char in "-_."
    )[:80]
    if safe in {"", ".", ".."}:
        safe = f"call{history_size}"
    return safe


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
        out_dir = _layout(workspace_root).tool_outputs
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_name = "".join(
            item if item.isalnum() or item in "-_" else "_"
            for item in tool_call.name
        )
        call_id = _safe_call_id(tool_call.id, history_size)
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
    "build_tool_execution_facts",
    "call_signature",
    "persist_tool_output",
    "persisted_output_path",
    "redact_json",
]


def _layout(root: Path) -> WorkspaceLayout:
    return WorkspaceLayout.for_workspace(root)
