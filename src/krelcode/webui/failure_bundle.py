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

__all__ = ["build_failure_bundle"]

#: 单条 trace 最多带多少事件（避免一条长链路把包撑爆）。
MAX_EVENTS_PER_TRACE = 400
#: payload 总体积上限（字符）；超出后只保留错误事件与首尾事件。
MAX_PAYLOAD_CHARS = 200_000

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
) -> dict[str, Any]:
    """只打包 errors > 0 的 trace（含事件 payload 与链路树）。"""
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
            size = _payload_size(event)
            if budget - size < 0 and not _is_failure(event):
                truncated = True
                continue
            budget -= size
            kept.append(dict(event))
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
        },
        "run": {
            "manifest": dict(manifest or {}),
            "metrics": dict(metrics or {}),
        },
        "traces": trees,
        "events": included,
    }
