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

from .event_filters import trace_tree, view_metadata

__all__ = [
    "build_decision_chain_report",
    "build_narrative_report",
    "build_failure_context_report",
    "build_tool_chain_report",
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
        "view": view_metadata(
            view_kind="lossy", schema_version="failure-bundle-v1",
            source="observability_events", event_count=len(events),
            event_cursor=max((_seq(item) for item in events), default=0),
            truncated=truncated, derived=True, lossy=True,
            filters={"run_id": run_id, "extra_keys": list(extra_keys)}),
    }


def _seq(event: Mapping[str, object]) -> int:
    value = event.get("sequence")
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value or 0))
    except ValueError:
        return 0


def _timestamp(event: Mapping[str, object]) -> float:
    value = event.get("timestamp")
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value or 0.0))
    except ValueError:
        return 0.0


def _project_event(
    event: Mapping[str, object],
    *,
    extra_keys: Sequence[str] = (),
) -> dict[str, object]:
    payload = event.get("payload")
    projected: dict[str, object] = {
        "sequence": _seq(event),
        "timestamp": _timestamp(event),
        "kind": str(event.get("kind") or ""),
        "name": str(event.get("name") or ""),
        "trace_id": str(event.get("trace_id") or ""),
        "span_id": str(event.get("span_id") or ""),
        "parent_span_id": str(event.get("parent_span_id") or ""),
        "turn_id": str(event.get("turn_id") or ""),
        "step": event.get("step", 0),
    }
    if isinstance(payload, Mapping):
        explicit = set(extra_keys)
        allowed = set(DEFAULT_ALLOWED_KEYS) | explicit
        filtered, dropped = _project_payload(
            payload, allowed=allowed, explicit=explicit)
        projected["payload"] = filtered
        if dropped:
            projected["payload_fields_dropped"] = len(dropped)
    else:
        projected["payload"] = {}
    return projected


def _failure_event(event: Mapping[str, object]) -> bool:
    if str(event.get("kind") or "") == "error":
        return True
    if str(event.get("name") or "") in _FAILURE_EVENT_NAMES:
        return True
    payload = event.get("payload")
    if not isinstance(payload, Mapping):
        return False
    if payload.get("error") or payload.get("error_kind"):
        return True
    if payload.get("is_error") is True:
        return True
    return False


def build_failure_context_report(
    events: Sequence[Mapping[str, object]],
    *,
    run_id: str = "",
    before: int = 40,
    after: int = 20,
) -> dict[str, object]:
    """Focused causal debugging window around the first failure event."""
    ordered = sorted(
        (dict(event) for event in events),
        key=lambda item: (_seq(item), str(item.get("name") or "")))
    failures = [
        (index, event) for index, event in enumerate(ordered)
        if _failure_event(event)
    ]
    if not failures:
        return {
            "schema_version": 1, "kind": "krelcode.failure_context",
            "run_id": run_id, "found": False, "failure": None,
            "causal_chain": [], "events": [], "window": {
                "before": max(0, int(before)), "after": max(0, int(after))},
            "view": view_metadata(
                view_kind="lossy", schema_version="failure-context-v1",
                source="observability_events", event_count=len(ordered),
                event_cursor=_seq(ordered[-1]) if ordered else 0,
                truncated=False, derived=True, lossy=True,
                filters={"run_id": run_id, "before": before, "after": after}),
        }
    failure_index, failure_event = failures[0]
    lo = max(0, failure_index - max(0, int(before)))
    hi = min(len(ordered), failure_index + max(0, int(after)) + 1)
    window_events = ordered[lo:hi]
    # Span ancestry: preserve the causal chain leading to the first failure.
    span_events: dict[str, list[dict[str, object]]] = {}
    for event in ordered:
        span_id = str(event.get("span_id") or "")
        if span_id:
            span_events.setdefault(span_id, []).append(event)
    chain_ids: list[str] = []
    current_span = str(failure_event.get("span_id") or "")
    seen: set[str] = set()
    while current_span and current_span not in seen:
        seen.add(current_span)
        chain_ids.append(current_span)
        first = span_events.get(current_span)
        if not first:
            break
        current_span = str(first[0].get("parent_span_id") or "")
    causal_chain: list[dict[str, object]] = []
    for span_id in reversed(chain_ids):
        span_items = span_events.get(span_id) or []
        if not span_items:
            continue
        causal_chain.append({
            "span_id": span_id,
            "parent_span_id": str(span_items[0].get("parent_span_id") or ""),
            "names": list(dict.fromkeys(str(item.get("name") or "") for item in span_items)),
            "first_sequence": _seq(span_items[0]),
            "last_sequence": _seq(span_items[-1]),
            "event_count": len(span_items),
        })
    window_payload = [
        {**_project_event(event), "is_failure": _failure_event(event)}
        for event in window_events
    ]
    failure_payload = _project_event(failure_event)
    return {
        "schema_version": 1,
        "kind": "krelcode.failure_context",
        "run_id": run_id,
        "found": True,
        "failure": {
            **failure_payload,
            "index": failure_index,
            "failure_count": len(failures),
        },
        "causal_chain": causal_chain,
        "events": window_payload,
        "window": {
            "before": max(0, int(before)), "after": max(0, int(after)),
            "start_sequence": _seq(window_events[0]) if window_events else 0,
            "end_sequence": _seq(window_events[-1]) if window_events else 0,
            "event_count": len(window_payload),
            "total_events": len(ordered),
            "truncated": len(window_payload) < len(ordered),
        },
        "view": view_metadata(
            view_kind="lossy", schema_version="failure-context-v1",
            source="observability_events", event_count=len(ordered),
            event_cursor=_seq(ordered[-1]) if ordered else 0,
            truncated=len(window_payload) < len(ordered),
            derived=True, lossy=True,
            filters={"run_id": run_id, "before": before, "after": after}),
    }


def build_tool_chain_report(
    events: Sequence[Mapping[str, object]],
    *,
    run_id: str = "",
) -> dict[str, object]:
    """Deterministic tool-call chain with approvals, decisions and side effects."""
    ordered = sorted(
        (dict(event) for event in events),
        key=lambda item: (_seq(item), str(item.get("name") or "")))
    calls: dict[str, dict[str, object]] = {}
    order: list[str] = []
    for event in ordered:
        name = str(event.get("name") or "")
        payload = event.get("payload")
        payload_map = payload if isinstance(payload, Mapping) else {}
        if name == "tool_call_started":
            tool_call = payload_map.get("tool_call")
            call_map = tool_call if isinstance(tool_call, Mapping) else {}
            call_id = str(call_map.get("id") or event.get("event_id") or _seq(event))
            if call_id not in calls:
                order.append(call_id)
            calls[call_id] = {
                "tool_call_id": call_id,
                "tool_name": str(call_map.get("name") or ""),
                "started_sequence": _seq(event),
                "started_at": _timestamp(event),
                "arguments": _project_payload(
                    dict(call_map.get("arguments") or {})
                    if isinstance(call_map.get("arguments"), Mapping) else {},
                    allowed=set(DEFAULT_ALLOWED_KEYS) | {"path", "paths", "file_path",
                                                          "target", "command", "argv"},
                    explicit={"path", "paths", "file_path", "target", "command", "argv"},
                )[0],
                "status": "running",
                "is_error": False,
                "completed_sequence": 0,
                "latency_ms": None,
                "side_effect_observed": False,
                "side_effect_status": "",
                "execution_status": "",
                "approvals": [],
                "decisions": [],
                "spans": [str(event.get("span_id") or "")],
            }
            continue
        tool_call_id = str(
            payload_map.get("tool_call_id")
            or (payload_map.get("tool_call") or {}).get("id")
            if isinstance(payload_map.get("tool_call"), Mapping)
            else payload_map.get("tool_call_id") or "")
        if name == "tool_call_completed":
            tool_call = payload_map.get("tool_call")
            call_map = tool_call if isinstance(tool_call, Mapping) else {}
            call_id = str(call_map.get("id") or tool_call_id or event.get("event_id") or _seq(event))
            if call_id not in calls:
                order.append(call_id)
                calls[call_id] = {
                    "tool_call_id": call_id,
                    "tool_name": str(call_map.get("name") or ""),
                    "started_sequence": 0, "started_at": 0.0,
                    "arguments": {}, "status": "running", "is_error": False,
                    "completed_sequence": 0, "latency_ms": None,
                    "side_effect_observed": False, "side_effect_status": "",
                    "execution_status": "", "approvals": [], "decisions": [],
                    "spans": [],
                }
            entry = calls[call_id]
            execution = payload_map.get("execution")
            execution_map = execution if isinstance(execution, Mapping) else {}
            entry["completed_sequence"] = _seq(event)
            entry["completed_at"] = _timestamp(event)
            entry["is_error"] = bool(payload_map.get("is_error"))
            entry["status"] = "error" if entry["is_error"] else "ok"
            entry["execution_status"] = str(execution_map.get("status") or "")
            entry["side_effect_observed"] = bool(
                execution_map.get("side_effect_observed"))
            entry["side_effect_status"] = str(
                execution_map.get("side_effect_status") or "")
            started_at = float(str(execution_map.get("started_at") or entry.get("started_at") or 0.0))
            ended_at = float(str(execution_map.get("ended_at") or _timestamp(event) or 0.0))
            entry["latency_ms"] = (
                max(0.0, (ended_at - started_at) * 1000.0)
                if started_at and ended_at else None)
            entry["content_chars"] = payload_map.get("content_chars", 0)
            entry["diagnostics_error_kind"] = str(
                (payload_map.get("diagnostics") or {}).get("error_kind")
                if isinstance(payload_map.get("diagnostics"), Mapping) else "")
            continue
        if name in {"approval_requested", "approval_resolved",
                    "security_decision_recorded", "permission_denied",
                    "hook_triggered", "middleware_evaluated"}:
            target_id = tool_call_id
            if not target_id and name in {"approval_requested", "approval_resolved"}:
                target_id = str(payload_map.get("request_id") or "")
            linked: dict[str, object] | None = calls.get(target_id)
            if linked is None:
                running = [calls[cid] for cid in reversed(order)
                           if calls[cid].get("status") == "running"]
                linked = running[0] if running else None
            if linked is None:
                continue
            item = _project_event(event)
            bucket = linked["approvals"] if name.startswith("approval") else linked["decisions"]
            if isinstance(bucket, list):
                bucket.append(item)
            spans = linked["spans"]
            span_id = str(event.get("span_id") or "")
            if isinstance(spans, list) and span_id and span_id not in spans:
                spans.append(span_id)
    tools = [calls[cid] for cid in order]
    return {
        "schema_version": 1,
        "kind": "krelcode.tool_chain",
        "run_id": run_id,
        "tools": tools,
        "count": len(tools),
        "view": view_metadata(
            view_kind="derived", schema_version="tool-chain-v1",
            source="observability_events", event_count=len(ordered),
            event_cursor=_seq(ordered[-1]) if ordered else 0,
            derived=True, lossy=True,
            filters={"run_id": run_id}),
    }


def build_decision_chain_report(
    events: Sequence[Mapping[str, object]],
    *,
    run_id: str = "",
) -> dict[str, object]:
    """Read-only chain of explicit routing/security/approval/plan decisions."""
    ordered = sorted(
        (dict(event) for event in events),
        key=lambda item: (_seq(item), str(item.get("name") or "")))
    decision_names = {
        "model_route_selected", "security_decision_recorded",
        "permission_denied", "approval_requested", "approval_resolved",
        "user_input_requested", "user_input_resolved",
        "hook_triggered", "middleware_evaluated", "acceptance_evaluated",
        "plan_updated", "recovery_decided", "context_compressed",
        "context_microcompacted", "error_classified", "memory_governance_changed",
        "decision_recorded",
    }
    decisions: list[dict[str, object]] = []
    for event in ordered:
        name = str(event.get("name") or "")
        if name not in decision_names:
            continue
        payload = event.get("payload")
        payload_map = payload if isinstance(payload, Mapping) else {}
        kind = name
        candidates: list[str] = []
        chosen = ""
        reason = ""
        decision = ""
        if name == "decision_recorded":
            kind = str(payload_map.get("decision_kind") or payload_map.get("kind") or "decision")
            raw_candidates = payload_map.get("candidates")
            if isinstance(raw_candidates, (list, tuple)):
                candidates = [str(item) for item in raw_candidates[:20]]
            chosen = str(payload_map.get("chosen") or "")
            reason = str(payload_map.get("reason") or "")[:300]
            decision = str(payload_map.get("policy") or payload_map.get("decision_id") or "")
        elif name == "model_route_selected":
            kind = "model_route"
            route = payload_map.get("model_route")
            route_map = route if isinstance(route, Mapping) else payload_map
            raw_candidates = route_map.get("candidates") or route_map.get("candidate_models")
            if isinstance(raw_candidates, (list, tuple)):
                candidates = [str(item) for item in raw_candidates[:20]]
            chosen = str(route_map.get("chosen") or route_map.get("selected")
                         or route_map.get("model") or route_map.get("selected_model") or "")
            reason = str(route_map.get("why") or route_map.get("reason")
                         or route_map.get("rule") or "")[:300]
        elif name in {"security_decision_recorded", "permission_denied",
                      "hook_triggered", "middleware_evaluated"}:
            kind = "security_guardrail"
            security = payload_map.get("security")
            security_map = security if isinstance(security, Mapping) else payload_map
            chosen = str(security_map.get("decision") or security_map.get("action")
                         or ("deny" if name == "permission_denied" or security_map.get("blocked") else "allow"))
            reason = str(security_map.get("reason") or payload_map.get("reason") or "")[:300]
            decision = str(security_map.get("policy") or security_map.get("rule") or "")
        elif name.startswith("approval") or name.startswith("user_input"):
            kind = "hitl"
            chosen = str(payload_map.get("decision") or payload_map.get("answered")
                         or ("requested" if name.endswith("requested") else "resolved"))
            reason = str(payload_map.get("reason") or payload_map.get("prompt") or "")[:300]
            decision = str(payload_map.get("request_id") or "")
        elif name == "acceptance_evaluated":
            kind = "acceptance"
            acceptance = payload_map.get("acceptance")
            acceptance_map = acceptance if isinstance(acceptance, Mapping) else payload_map
            chosen = "pass" if acceptance_map.get("passed") else str(
                acceptance_map.get("status") or "fail")
            reason = str(acceptance_map.get("reason") or "")[:300]
        elif name == "plan_updated":
            kind = "plan"
            control = payload_map.get("plan_control")
            control_map = control if isinstance(control, Mapping) else {}
            chosen = str(control_map.get("mode") or "updated")
            reason = str(payload_map.get("explanation") or "")[:300]
            decision = str(control_map.get("approval") or "")
        elif name == "recovery_decided":
            kind = "recovery"
            chosen = str(payload_map.get("strategy") or "")
            reason = str(payload_map.get("reason") or "")[:300]
            decision = str(payload_map.get("failure_class") or "")
        elif name in {"context_compressed", "context_microcompacted"}:
            kind = "compaction"
            chosen = str(payload_map.get("strategy") or "microcompact")
            reason = f"{payload_map.get('before_tokens', 0)}->{payload_map.get('after_tokens', 0)}"
        elif name == "error_classified":
            kind = "error_classification"
            chosen = str(payload_map.get("classification") or payload_map.get("error_kind") or "")
            reason = str(payload_map.get("reason") or "")[:300]
        elif name == "memory_governance_changed":
            kind = "memory_governance"
            chosen = str(payload_map.get("action") or "")
            reason = str(payload_map.get("reason") or "")[:300]
        decisions.append({
            "sequence": _seq(event),
            "timestamp": _timestamp(event),
            "kind": kind,
            "decision_type": name,
            "candidates": candidates,
            "chosen": chosen,
            "reason": reason,
            "policy": decision,
            "span_id": str(event.get("span_id") or ""),
            "trace_id": str(event.get("trace_id") or ""),
            "turn_id": str(event.get("turn_id") or ""),
            "step": event.get("step", 0),
        })
    return {
        "schema_version": 1,
        "kind": "krelcode.decision_chain",
        "run_id": run_id,
        "decisions": decisions,
        "count": len(decisions),
        "view": view_metadata(
            view_kind="derived", schema_version="decision-chain-v1",
            source="observability_events", event_count=len(ordered),
            event_cursor=_seq(ordered[-1]) if ordered else 0,
            derived=True, lossy=False, filters={"run_id": run_id}),
    }


def build_narrative_report(
    events: Sequence[Mapping[str, object]],
    *,
    run_id: str = "",
    after_sequence: int = 0,
    limit: int = 200,
) -> dict[str, object]:
    """Incremental, derived story/narrative projection over execution events."""
    ordered = sorted(
        (dict(event) for event in events),
        key=lambda item: (_seq(item), str(item.get("name") or "")))
    after = max(0, int(after_sequence))
    available = [event for event in ordered if _seq(event) > after]
    capped = max(1, min(int(limit), 2_000))
    selected = available[:capped]
    nodes: list[dict[str, object]] = []
    current_phase = "run"
    for event in selected:
        name = str(event.get("name") or "")
        payload = event.get("payload")
        payload_map = payload if isinstance(payload, Mapping) else {}
        sequence = _seq(event)
        title = name
        status = "ok"
        kind = "event"
        refs: dict[str, object] = {
            "span_id": str(event.get("span_id") or ""),
            "turn_id": str(event.get("turn_id") or ""),
        }
        if name == "run_started":
            kind, current_phase, status = "phase", "turn", "running"
            raw_input = str(payload_map.get("user_input") or payload_map.get("goal") or "")
            title = f"turn: {raw_input[:120]}" if raw_input else "turn started"
        elif name == "step_started":
            kind, current_phase, status = "phase", f"step:{payload_map.get('step', 0)}", "running"
            title = f"step {payload_map.get('step', 0)}"
        elif name == "loop_phase":
            kind, status = "phase", str(payload_map.get("phase") or "phase")
            title = f"phase {payload_map.get('phase') or '?'}"
        elif name == "plan_updated":
            kind = "plan"
            items = payload_map.get("items")
            statuses = payload_map.get("statuses")
            item_list = [str(item) for item in items[:10]] if isinstance(items, (list, tuple)) else []
            refs["item_count"] = len(items) if isinstance(items, (list, tuple)) else 0
            title = f"plan updated: {', '.join(item_list)[:160]}" if item_list else "plan updated"
            if isinstance(statuses, (list, tuple)):
                refs["statuses"] = [str(item) for item in statuses[:10]]
        elif name in {"llm_response_received", "llm_attempt_completed"}:
            kind = "model"
            model = str(payload_map.get("model") or "")
            outcome = str(payload_map.get("outcome") or "completed")
            status = "ok" if outcome in {"completed", "success"} else outcome
            title = f"model {model} · {outcome}" if model else f"model {outcome}"
        elif name == "tool_call_started":
            kind = "tool"
            call = payload_map.get("tool_call")
            call_map = call if isinstance(call, Mapping) else {}
            refs["tool_call_id"] = str(call_map.get("id") or "")
            title = f"tool {call_map.get('name') or '?'} started"
            status = "running"
        elif name == "tool_call_completed":
            kind = "tool"
            call = payload_map.get("tool_call")
            call_map = call if isinstance(call, Mapping) else {}
            refs["tool_call_id"] = str(call_map.get("id") or "")
            is_error = bool(payload_map.get("is_error"))
            status = "error" if is_error else "ok"
            title = f"tool {call_map.get('name') or '?'} {'failed' if is_error else 'completed'}"
        elif name in {"approval_requested", "approval_resolved",
                      "security_decision_recorded", "permission_denied",
                      "acceptance_evaluated", "hook_triggered"}:
            kind = "decision"
            status = str(payload_map.get("decision") or payload_map.get("action") or "recorded")
            title = f"{name}: {status}"
        elif name in {"memory_loaded", "memory_written", "memory_governance_changed",
                      "knowledge_loaded"}:
            kind = "context"
            title = name
        elif name in {"context_compressed", "context_microcompacted"}:
            kind = "compaction"
            title = f"{name}: {payload_map.get('before_tokens', 0)}->{payload_map.get('after_tokens', 0)}"
        elif name in {"run_finished", "run_failed", "run_cancelled"}:
            kind, current_phase = "phase", "done"
            status = "succeeded" if name == "run_finished" else name.removeprefix("run_")
            title = f"run {status}"
        elif name in {"error_occurred", "error_classified"}:
            kind, status = "error", "error"
            title = f"{name}: {str(payload_map.get('error') or payload_map.get('reason') or '')[:120]}"
        nodes.append({
            "sequence": sequence, "timestamp": _timestamp(event),
            "kind": kind, "phase": current_phase, "name": name,
            "title": title, "status": status, "refs": refs,
        })
    cursor = _seq(selected[-1]) if selected else after
    total_cursor = _seq(ordered[-1]) if ordered else after
    return {
        "schema_version": 1,
        "kind": "krelcode.narrative",
        "run_id": run_id,
        "nodes": nodes,
        "count": len(nodes),
        "incremental": {
            "after_sequence": after,
            "cursor": cursor,
            "next_after_sequence": cursor,
            "has_more": len(available) > capped,
            "returned": len(nodes),
            "total_available": len(available),
            "latest_sequence": total_cursor,
        },
        "view": view_metadata(
            view_kind="lossy", schema_version="narrative-v1",
            source="observability_events", event_cursor=cursor,
            event_count=len(ordered),
            truncated=len(available) > capped, derived=True, lossy=True,
            filters={"run_id": run_id, "after_sequence": after, "limit": limit}),
    }
