"""Content capture and trace correlation helpers for audit events."""

from __future__ import annotations

import re
from typing import Any, Mapping

from ..contracts.content_capture import ContentCapturePolicy
from krelcode.core.events import AgentEvent
from ..core.redact import SecretRedactor


SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|client[_-]?secret|secret|password|passwd|cookie|"
    r"authorization|proxy[_-]?authorization|private[_-]?key)"
)
DEFAULT_MAX_VALUE_CHARS = 4_000


def safe_text(
    value: Any,
    *,
    redactor: SecretRedactor,
    max_chars: int = DEFAULT_MAX_VALUE_CHARS,
) -> str:
    text = str(value if value is not None else "")
    text = redactor.redact(text)
    if len(text) > max_chars:
        text = text[:max_chars] + f"…（截断 {len(text) - max_chars} chars）"
    return text


def redact_value(
    value: Any,
    redactor: SecretRedactor,
    *,
    depth: int = 0,
) -> Any:
    """Redact string leaves while retaining JSON-safe structure."""

    if depth > 12:
        return "[depth-limit]"
    if isinstance(value, str):
        return safe_text(value, redactor=redactor)
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            key = safe_text(raw_key, redactor=redactor, max_chars=120)
            if SENSITIVE_KEY_RE.search(str(raw_key)):
                result[key] = "***"
            else:
                result[key] = redact_value(
                    raw_value, redactor, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        return [
            redact_value(item, redactor, depth=depth + 1)
            for item in value
        ]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return safe_text(value, redactor=redactor)


def capture_text(
    value: Any,
    redactor: SecretRedactor,
    capture: ContentCapturePolicy,
    field: str,
) -> str:
    if not capture.allows(field):
        return ""
    return safe_text(value, redactor=redactor)


def capture_value(
    value: Any,
    redactor: SecretRedactor,
    capture: ContentCapturePolicy,
    field: str,
) -> Any:
    if not capture.allows(field):
        return {}
    return redact_value(value, redactor)


def capture_record_data(
    event_type: str,
    data: Mapping[str, Any],
    capture: ContentCapturePolicy,
) -> Mapping[str, Any]:
    selected = dict(data)
    fields: dict[str, tuple[str, str]] = {
        "user_input": ("content", "prompt"),
        "tool_call": ("arguments", "tool_arguments"),
        "tool_result": ("content", "tool_results"),
        "run_finished": ("final_text", "model_output"),
        "artifact_changed": ("uri", "paths"),
    }
    target = fields.get(str(event_type))
    if target is None or capture.allows(target[1]):
        return selected
    key = target[0]
    if key in selected:
        selected[key] = [] if isinstance(selected[key], list) else (
            {} if isinstance(selected[key], Mapping) else "")
    return selected


def event_correlation(event: AgentEvent) -> dict[str, str]:
    """Extract stable audit-to-trace identifiers from known event surfaces."""

    correlation: dict[str, str] = {}
    direct = (
        "trace_id",
        "span_id",
        "parent_span_id",
        "traceparent",
        "task_id",
        "business_task_id",
        "runtime_execution_id",
        "context_manifest_id",
        "team_id",
        "root_task_id",
        "work_item_id",
        "task_run_id",
        "turn_id",
        "session_id",
        "tool_call_id",
        "action_id",
        "approval_id",
        "request_id",
        "call_id",
        "attempt_id",
        "agent_id",
        "delegation_id",
        "environment_id",
        "artifact_id",
        "verifier_id",
    )
    for name in direct:
        value = getattr(event, name, "")
        if value:
            correlation[name] = str(value)
    for name in (
        "security",
        "detail",
        "metadata",
        "evidence",
        "acceptance",
        "approval_request",
        "application",
        "agent_contract",
        "workflow",
    ):
        value = getattr(event, name, None)
        if isinstance(value, Mapping):
            _collect_correlation(value, correlation)
    tool_call = getattr(event, "tool_call", None)
    tool_call_id = str(getattr(tool_call, "id", "") or "")
    if tool_call_id:
        correlation.setdefault("tool_call_id", tool_call_id)
    links = getattr(event, "trace_links", ())
    if isinstance(links, (list, tuple)):
        for item in links:
            if not isinstance(item, Mapping):
                continue
            trace_id = str(item.get("trace_id") or "")
            span_id = str(item.get("span_id") or "")
            if trace_id and span_id:
                correlation.setdefault("linked_trace_id", trace_id)
                correlation.setdefault("linked_span_id", span_id)
                correlation.setdefault(
                    "trace_link_relation",
                    str(item.get("relation") or "related"),
                )
                break
    return correlation


def _collect_correlation(
    value: Mapping[str, object],
    output: dict[str, str],
    *,
    depth: int = 0,
) -> None:
    if depth > 4:
        return
    for raw_key, raw_value in value.items():
        key = str(raw_key)
        if key in {
            "trace_id",
            "span_id",
            "parent_span_id",
            "traceparent",
            "task_id",
            "business_task_id",
            "runtime_execution_id",
            "context_manifest_id",
            "team_id",
            "root_task_id",
            "work_item_id",
            "task_run_id",
            "turn_id",
            "session_id",
            "tool_call_id",
            "action_id",
            "approval_id",
            "request_id",
            "call_id",
            "attempt_id",
            "agent_id",
            "delegation_id",
            "environment_id",
            "artifact_id",
            "verifier_id",
        } and raw_value not in (None, ""):
            output.setdefault(key, str(raw_value))
        elif isinstance(raw_value, Mapping):
            _collect_correlation(raw_value, output, depth=depth + 1)


__all__ = [
    "DEFAULT_MAX_VALUE_CHARS",
    "SENSITIVE_KEY_RE",
    "capture_record_data",
    "capture_text",
    "capture_value",
    "event_correlation",
    "redact_value",
    "safe_text",
]
