"""失败链路的最小复现包。

排查只需要"出错的那条链路"：整 run 导出往往几十 MB，贴进 issue 不现实。
这里从 journal 事件里筛出**含错误的 trace**，带上有界的 payload 与同一份
链路树，并明确标注是否被截断。

保密：payload 在写入 journal 前已由 ObservabilitySink 脱敏并限长，
本模块不再二次处理，只在 `payload_policy` 里说明来源。
"""

from __future__ import annotations

import time
from typing import Any, Iterable, Mapping, Sequence

from .event_filters import trace_tree

__all__ = [
    "ALWAYS_DENIED_KEYS",
    "DEFAULT_ALLOWED_KEYS",
    "OPT_IN_CONTENT_KEYS",
    "build_failure_bundle",
]

#: 单条 trace 最多带多少事件（避免一条长链路把包撑爆）。
MAX_EVENTS_PER_TRACE = 400
#: payload 总体积上限（字符）；超出后只保留错误事件与首尾事件。
MAX_PAYLOAD_CHARS = 200_000

#: 默认只带出的字段 —— 定位错误需要的元信息，不含用户正文。
DEFAULT_ALLOWED_KEYS = frozenset({
    "error", "error_class", "error_type", "error_code", "message", "detail",
    "details", "reason", "status", "status_code", "code", "exit_code",
    "tool", "tool_name", "command", "argv", "path", "paths", "cwd", "target",
    "kind", "phase", "step", "attempt", "retry", "retries", "max_retries",
    "duration_ms", "elapsed_ms", "timeout_ms", "provider", "model", "usage",
    "tokens", "input_tokens", "output_tokens", "verdict", "severity",
    "exception", "exception_type", "stack", "traceback", "suggestion", "hint",
    "count", "counts", "limit", "truncated", "trace_id", "span_id", "turn_id",
    "session_id", "task_id", "subagent", "name",
    "meta", "metadata", "context", "attributes", "params", "args",
})

#: 正文类字段：默认丢弃，排查需要时用 ``[webui].failure_bundle_keys`` 显式放行。
OPT_IN_CONTENT_KEYS = frozenset({
    "output", "stdout", "stderr", "text", "body", "raw", "html", "diff",
    "patch", "image", "images", "attachments", "blob", "data", "content",
    "contents", "messages", "prompt", "prompts", "system_prompt",
    "user_prompt",
})

#: 任何层级都不带出的字段（凭据类）。即使写进 extra_keys 也拒绝。
ALWAYS_DENIED_KEYS = frozenset({
    "api_key", "apikey", "api_token", "authorization", "auth", "auth_token",
    "access_token", "refresh_token", "id_token", "bearer", "token",
    "tokens_raw", "secret", "client_secret", "password", "passwd", "credential",
    "credentials", "cookie", "cookies", "set_cookie", "private_key",
    "session_key", "env", "environment", "headers", "raw_headers",
})

#: 允许的嵌套深度与单值长度上限（再深的层只保留 key 名）。
_MAX_DEPTH = 3
_MAX_STR = 2_000
_MAX_ITEMS = 20

_FAILURE_EVENT_NAMES = frozenset({
    "error_occurred",
    "error_classified",
    "run_failed",
    "run_cancelled",
    "protocol_error",
    "acceptance_failed",
})


def _is_failure(event: Mapping[str, object]) -> bool:
    if str(event.get("kind", "")) == "error":
        return True
    name = str(event.get("name", ""))
    if name in _FAILURE_EVENT_NAMES:
        return True
    payload = event.get("payload")
    return isinstance(payload, Mapping) and bool(payload.get("error"))


def _project_value(
    value: object,
    depth: int,
    *,
    allowed: frozenset[str] | set[str] = DEFAULT_ALLOWED_KEYS,
    explicit: frozenset[str] | set[str] = frozenset(),
) -> object:
    if isinstance(value, str):
        return value if len(value) <= _MAX_STR else value[:_MAX_STR] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if depth >= _MAX_DEPTH:
        return "<nested>"
    if isinstance(value, Mapping):
        return _project_payload(value, depth + 1, allowed=allowed,
                                explicit=explicit)[0]
    if isinstance(value, (list, tuple)):
        return [
            _project_value(item, depth + 1, allowed=allowed, explicit=explicit)
            for item in list(value)[:_MAX_ITEMS]
        ]
    return str(value)[:_MAX_STR]


def _project_payload(
    payload: Mapping[str, object],
    depth: int = 0,
    *,
    allowed: frozenset[str] | set[str] = DEFAULT_ALLOWED_KEYS,
    explicit: frozenset[str] | set[str] = frozenset(),
) -> tuple[dict[str, object], list[str]]:
    """按字段白名单裁剪 payload，返回 (裁剪后的 payload, 被丢弃的字段名)。"""
    kept: dict[str, object] = {}
    dropped: list[str] = []
    for raw_key, value in payload.items():
        key = str(raw_key)
        lowered = key.lower()
        if lowered in ALWAYS_DENIED_KEYS:
            dropped.append(key)
            continue
        known = lowered in allowed or key in allowed
        # 正文类字段只在显式放行时带出（默认防泄露，按需排查）
        if lowered in OPT_IN_CONTENT_KEYS and not explicit:
            dropped.append(key)
            continue
        if not known:
            dropped.append(key)
            continue
        kept[key] = _project_value(
            value, depth, allowed=allowed, explicit=explicit)
    return kept, dropped


def _payload_size(event: Mapping[str, object]) -> int:
    payload = event.get("payload")
    if not isinstance(payload, Mapping):
        return 0
    return sum(len(str(key)) + len(str(value)) for key, value in payload.items())


def build_failure_bundle(
    *,
    run_id: str,
    events: Sequence[Mapping[str, object]],
    manifest: Mapping[str, object] | None = None,
    metrics: Mapping[str, object] | None = None,
    max_events_per_trace: int = MAX_EVENTS_PER_TRACE,
    max_payload_chars: int = MAX_PAYLOAD_CHARS,
    extra_keys: Sequence[str] = (),
) -> dict[str, Any]:
    """只打包 errors > 0 的 trace（含事件 payload 与链路树）。

    payload 先按 ``DEFAULT_ALLOWED_KEYS`` 做字段级白名单（凭据与整段正文一律
    拒绝），``extra_keys`` 可放行额外字段（如排查需要 ``output``）。
    """
    failing_traces: dict[str, list[Mapping[str, object]]] = {}
    for event in events:
        trace_id = str(event.get("trace_id", ""))
        if not trace_id:
            continue
        failing_traces.setdefault(trace_id, [])
        if _is_failure(event):
            failing_traces[trace_id].append(event)

    failed_ids = {trace_id for trace_id, hits in failing_traces.items() if hits}
    included: list[dict[str, Any]] = []
    trees: list[dict[str, Any]] = []
    budget = max(0, int(max_payload_chars))
    truncated = False
    explicit = {str(key) for key in extra_keys} - set(ALWAYS_DENIED_KEYS)
    allowed = set(DEFAULT_ALLOWED_KEYS) | explicit
    dropped_fields: dict[str, int] = {}
    for trace_id in sorted(failed_ids):
        trace_events = [
            event for event in events
            if str(event.get("trace_id", "")) == trace_id
        ]
        if len(trace_events) > max_events_per_trace:
            truncated = True
            trace_events = trace_events[-max_events_per_trace:]
        kept: list[dict[str, Any]] = []
        for event in trace_events:
            projected = dict(event)
            payload = projected.get("payload")
            if isinstance(payload, Mapping):
                filtered, dropped = _project_payload(
                    payload, allowed=allowed, explicit=explicit)
                projected["payload"] = filtered
                for key in dropped:
                    dropped_fields[key] = dropped_fields.get(key, 0) + 1
            size = _payload_size(projected)
            if budget - size < 0 and not _is_failure(projected):
                truncated = True
                continue
            budget -= size
            kept.append(projected)
        included.extend(kept)
        trees.extend(trace_tree(kept))

    included.sort(key=lambda item: int(item.get("sequence") or 0))
    return {
        "schema_version": 1,
        "kind": "krelcode.failure_bundle",
        "run_id": run_id,
        "exported_at": time.time(),
        "payload_policy": (
            "payload 已在写入 journal 前由 ObservabilitySink 脱敏并限长；"
            "本包只做筛选与截断"),
        "counters": {
            "events_total": len(events),
            "events_included": len(included),
            "traces_total": len({str(e.get("trace_id", "")) for e in events
                                 if e.get("trace_id")}),
            "traces_failed": len(failed_ids),
            "truncated": truncated,
            "payload_keys_included": len(allowed),
            "payload_fields_dropped": sum(dropped_fields.values()),
        },
        "payload_whitelist": {
            "allowed": sorted(allowed),
            "always_denied": sorted(ALWAYS_DENIED_KEYS),
            "opt_in_content": sorted(OPT_IN_CONTENT_KEYS),
            "dropped_fields": dict(sorted(dropped_fields.items())),
        },
        "run": {
            "manifest": dict(manifest or {}),
            "metrics": dict(metrics or {}),
        },
        "traces": trees,
        "events": included,
    }
