"""事件过滤与 trace 聚合（Web UI 的服务端查询语义）。

拆出原因：``webui/server.py`` 承担路由与鉴权，事件查询的"按 trace/关键事件过滤"
与"run → trace → turn → step → span 树"是独立、可单测的纯函数。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from krelcode.core.layout import WorkspaceLayout
from krelcode.contracts.agent_semantics import BusinessFlow, BusinessFlowReport
from krelcode.observability.health_stats import build_business_flow_report
from krelcode.observability.semantic_subagent import build_trace_diff_report
from krelcode.observability.semantic_trace import build_semantic_trace
from krelcode.state.session.restore import build_time_travel_report, replay_time_travel
from krelcode.state.session.rewind import create_time_travel_fork_plan
from krelcode.state.session.lifecycle import WorkspaceSnapshotStore

__all__ = [
    "business_flow_report",
    "view_metadata",
    "time_travel_report",
    "time_travel_replay",
    "time_travel_fork",
    "filter_events",
    "group_traces",
    "memory_operations_report",
    "trace_diff_report",
    "trace_tree",
]


def view_metadata(
    *,
    view_kind: str,
    schema_version: str,
    source: str,
    event_cursor: int = 0,
    event_count: int = 0,
    truncated: bool = False,
    derived: bool = True,
    lossy: bool = False,
    filters: Mapping[str, object] | None = None,
    canonical_source: str = "observability_events",
) -> dict[str, object]:
    """Explicit provenance/lossiness contract for every read-only projection."""
    return {
        "view_kind": view_kind,
        "schema_version": schema_version,
        "source": source,
        "canonical_source": canonical_source,
        "event_cursor": max(0, _as_int(event_cursor)),
        "event_count": max(0, _as_int(event_count)),
        "truncated": bool(truncated),
        "derived": bool(derived),
        "lossy": bool(lossy),
        "authoritative": not derived and not lossy,
        "filters": dict(filters or {}),
    }


def _event_cursor(events: Sequence[Any]) -> int:
    cursor = 0
    for event in events:
        if isinstance(event, Mapping):
            cursor = max(cursor, _as_int(event.get("sequence")))
        else:
            cursor = max(cursor, _as_int(getattr(event, "sequence", 0)))
    return cursor


def _csv(query: Mapping[str, Sequence[str]], key: str) -> tuple[str, ...]:
    values = query.get(key) or ()
    items: list[str] = []
    for value in values:
        items.extend(part.strip() for part in str(value).split(","))
    return tuple(item for item in items if item)


def _as_int(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


def _as_float(value: object) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (str, bytes, bytearray)):
        try:
            return float(value)
        except ValueError:
            return 0.0
    return 0.0


def filter_events(
    events: Sequence[Mapping[str, object]],
    query: Mapping[str, Sequence[str]],
) -> list[dict[str, Any]]:
    """按 kinds / names / trace / turn 过滤（值都可逗号分隔）。"""
    kinds = set(_csv(query, "kinds"))
    names = set(_csv(query, "names"))
    traces = set(_csv(query, "trace"))
    turns = set(_csv(query, "turn"))
    output: list[dict[str, Any]] = []
    for event in events:
        if kinds and str(event.get("kind", "")) not in kinds:
            continue
        if names and str(event.get("name", "")) not in names:
            continue
        if traces and str(event.get("trace_id", "")) not in traces:
            continue
        if turns and str(event.get("turn_id", "")) not in turns:
            continue
        output.append(dict(event))
    return output


def group_traces(
    events: Sequence[Mapping[str, object]],
) -> list[dict[str, Any]]:
    """按 trace_id 聚合：事件数、错误数、首末时间、涉及的 turn、kind 分布。"""
    groups: dict[str, dict[str, Any]] = {}
    for event in events:
        trace_id = str(event.get("trace_id", ""))
        if not trace_id:
            continue
        group = groups.setdefault(trace_id, {
            "trace_id": trace_id,
            "events": 0,
            "errors": 0,
            "first_at": 0.0,
            "last_at": 0.0,
            "turns": [],
            "kinds": {},
        })
        group["events"] = int(group["events"]) + 1
        if str(event.get("kind", "")) == "error":
            group["errors"] = int(group["errors"]) + 1
        timestamp = _as_float(event.get("timestamp"))
        if not group["first_at"] or timestamp < float(group["first_at"]):
            group["first_at"] = timestamp
        if timestamp > float(group["last_at"]):
            group["last_at"] = timestamp
        turn = str(event.get("turn_id", ""))
        if turn and turn not in group["turns"]:
            group["turns"].append(turn)
        kinds = group["kinds"]
        kind = str(event.get("kind", ""))
        kinds[kind] = int(kinds.get(kind, 0)) + 1
    return sorted(groups.values(), key=lambda item: item["last_at"], reverse=True)


def _nest_spans(
    spans: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """按 ``parent_span_id`` 把 span 组成真正的父子树。

    父 span 不在同一 step（跨 step/turn，或事件缺父）时作为该 step 的根；
    父链成环（异常数据）时同样降级为根，且永不进入死循环。
    """
    nodes: dict[str, dict[str, Any]] = {}
    for span in spans:
        nodes[str(span["span_id"])] = {**span, "children": []}
    roots: list[dict[str, Any]] = []
    for node in nodes.values():
        parent = nodes.get(str(node.get("parent_span_id", "")))
        if parent is None or parent is node or _would_cycle(nodes, node):
            roots.append(node)
        else:
            parent["children"].append(node)

    def _sort(items: list[dict[str, Any]]) -> None:
        items.sort(key=lambda item: (float(item["first_at"]), item["span_id"]))
        for item in items:
            _sort(item["children"])

    _sort(roots)
    return roots


def _would_cycle(
    nodes: Mapping[str, dict[str, Any]],
    start: Mapping[str, Any],
    *,
    limit: int = 64,
) -> bool:
    """从 start 沿父链上溯，若回到 start 则说明数据成环。"""
    seen = 0
    current = nodes.get(str(start.get("parent_span_id", "")))
    while current is not None and seen <= limit:
        if current is start:
            return True
        current = nodes.get(str(current.get("parent_span_id", "")))
        seen += 1
    return seen > limit


def trace_tree(
    events: Sequence[Mapping[str, object]],
) -> list[dict[str, Any]]:
    """把事件组织成 trace → turn → step → span 的树（只含定位信息，不含 payload）。"""
    traces: dict[str, dict[str, Any]] = {}
    for event in events:
        trace_id = str(event.get("trace_id", "")) or "(no-trace)"
        trace = traces.setdefault(trace_id, {
            "trace_id": trace_id if trace_id != "(no-trace)" else "",
            "events": 0, "errors": 0,
            "first_at": 0.0, "last_at": 0.0, "turns": {},
        })
        trace["events"] = int(trace["events"]) + 1
        kind = str(event.get("kind", ""))
        if kind == "error":
            trace["errors"] = int(trace["errors"]) + 1
        timestamp = _as_float(event.get("timestamp"))
        if not trace["first_at"] or timestamp < float(trace["first_at"]):
            trace["first_at"] = timestamp
        if timestamp > float(trace["last_at"]):
            trace["last_at"] = timestamp
        turn_id = str(event.get("turn_id", "")) or "(no-turn)"
        turn = trace["turns"].setdefault(turn_id, {
            "turn_id": turn_id if turn_id != "(no-turn)" else "",
            "events": 0, "steps": {},
        })
        turn["events"] = int(turn["events"]) + 1
        step_key = _as_int(event.get("step"))
        step = turn["steps"].setdefault(step_key, {
            "step": step_key, "events": 0, "spans": {},
        })
        step["events"] = int(step["events"]) + 1
        span_id = str(event.get("span_id", "")) or f"step-{step_key}"
        span = step["spans"].setdefault(span_id, {
            "span_id": span_id,
            "parent_span_id": str(event.get("parent_span_id", "")),
            "name": str(event.get("name", "")),
            "kind": kind,
            "events": 0,
            "first_at": timestamp,
            "last_at": timestamp,
            "names": {},
        })
        span["events"] = int(span["events"]) + 1
        names = span["names"]
        name = str(event.get("name", ""))
        names[name] = int(names.get(name, 0)) + 1
        span["first_at"] = min(float(span["first_at"]), timestamp)
        span["last_at"] = max(float(span["last_at"]), timestamp)

    output: list[dict[str, Any]] = []
    for trace in traces.values():
        turns = []
        for turn in trace.pop("turns").values():
            steps = []
            for step in turn["steps"].values():
                steps.append({
                    "step": step["step"],
                    "events": step["events"],
                    "spans": _nest_spans(step["spans"].values()),
                })
            steps.sort(key=lambda item: item["step"])
            turns.append({
                "turn_id": turn["turn_id"],
                "events": turn["events"],
                "steps": steps,
            })
        output.append({**trace, "turns": turns})
    return sorted(output, key=lambda item: item["last_at"], reverse=True)


def business_flow_report(
    store: Any,
    *,
    session_id: str = "",
    run_id: str = "",
) -> dict[str, Any]:
    """Build a session- or run-scoped business-flow view from persisted events."""
    summaries: list[Mapping[str, object]] = []
    for summary in store.list_runs(limit=1_000):
        candidate = str(summary.get("run_id") or "")
        if not candidate:
            continue
        if run_id and candidate != run_id:
            continue
        if session_id and str(summary.get("session_id") or "") != session_id:
            continue
        summaries.append(summary)
    if run_id and not summaries:
        run_payload = store.get_run(run_id)
        manifest = run_payload.get("manifest")
        if (
            isinstance(manifest, Mapping)
            and (
                not session_id
                or str(manifest.get("session_id") or "") == session_id
            )
        ):
            summaries = [manifest]
    flows: list[BusinessFlow] = []
    for summary in summaries:
        rid = str(summary.get("run_id") or "")
        if not rid:
            continue
        events = store.events_after(rid, 0, limit=50_000)
        trace = build_semantic_trace(events)
        report = build_business_flow_report(
            trace,
            events,
            session_id=str(summary.get("session_id") or ""),
            run_id=rid,
        )
        flows.extend(report.flows)
    flows.sort(key=lambda item: (item.started_at, item.flow_id))
    resolved_session = session_id or next(
        (item.session_id for item in flows if item.session_id), "")
    payload = BusinessFlowReport(
        session_id=resolved_session,
        run_id=run_id,
        flows=tuple(flows),
    ).to_dict()
    event_total = 0
    cursor = 0
    for summary in summaries:
        rid = str(summary.get("run_id") or "")
        if not rid:
            continue
        events = store.events_after(rid, 0, limit=50_000)
        event_total += len(events)
        cursor = max(cursor, _event_cursor(events))
    payload["view"] = view_metadata(
        view_kind="derived", schema_version="business-flow-v1",
        source="agent_semantic_trace", event_cursor=cursor,
        event_count=event_total, derived=True, lossy=False,
        filters={"session_id": session_id, "run_id": run_id})
    return payload


def _manifest_mapping(store: Any, run_id: str) -> dict[str, object] | None:
    payload = store.get_run(run_id)
    manifest = payload.get("manifest")
    if not isinstance(manifest, Mapping):
        return None
    return {str(key): value for key, value in manifest.items()}


def _event_task_id(events: Sequence[Any]) -> str:
    for event in events:
        if getattr(event, "name", "") != "run_started":
            continue
        payload = getattr(event, "payload", {})
        if isinstance(payload, Mapping):
            return str(payload.get("task_id") or "")
    return ""


def _business_outcome_status(
    store: Any,
    *,
    trace_id: str,
    task_id: str,
) -> str:
    matches = [
        item for item in store.outcomes()
        if (
            (trace_id and item.trace_id == trace_id)
            or (task_id and item.task_id == task_id)
        )
    ]
    if not matches:
        return ""
    latest = max(matches, key=lambda item: (
        item.recorded_at, item.outcome_id))
    status = latest.status
    return str(getattr(status, "value", status) or "")


def trace_diff_report(
    store: Any,
    *,
    success_run_id: str,
    failed_run_id: str,
) -> dict[str, Any]:
    """Compare two persisted runs without replaying models/tools/side effects."""
    if not success_run_id or not failed_run_id:
        raise ValueError("trace-diff 需要 success_run_id 和 failed_run_id")
    if success_run_id == failed_run_id:
        raise ValueError("trace-diff 需要两个不同的 run_id")
    success_events = tuple(
        store.events_after(success_run_id, 0, limit=50_000))
    failed_events = tuple(
        store.events_after(failed_run_id, 0, limit=50_000))
    success_trace = build_semantic_trace(success_events)
    failed_trace = build_semantic_trace(failed_events)
    payload = build_trace_diff_report(
        success_trace,
        failed_trace,
        success_events=success_events,
        failed_events=failed_events,
        success_manifest=_manifest_mapping(store, success_run_id),
        failed_manifest=_manifest_mapping(store, failed_run_id),
        success_business_status=_business_outcome_status(
            store,
            trace_id=success_trace.trace_id,
            task_id=_event_task_id(success_events),
        ),
        failed_business_status=_business_outcome_status(
            store,
            trace_id=failed_trace.trace_id,
            task_id=_event_task_id(failed_events),
        ),
    ).to_dict()
    payload["view"] = view_metadata(
        view_kind="derived", schema_version="trace-diff-v1",
        source="agent_semantic_trace", event_cursor=max(
            _event_cursor(success_events), _event_cursor(failed_events)),
        event_count=len(success_events) + len(failed_events),
        derived=True, lossy=False,
        filters={"success_run_id": success_run_id,
                 "failed_run_id": failed_run_id})
    return payload
def memory_operations_report(
    workspace_root: Path | str,
    *,
    run_id: str = "",
    session_id: str = "",
    trace_id: str = "",
    turn_id: str = "",
    operation: str = "",
    action: str = "",
    memory_id: str = "",
    status: str = "",
    order: str = "desc",
    limit: int = 500,
    include_user: bool = False,
) -> dict[str, Any]:
    """Read-only filter over the dedicated memory operation ledger."""
    layout = WorkspaceLayout.for_workspace(workspace_root)
    paths = [layout.memory / "lineage.jsonl"]
    if include_user:
        paths.append(
            WorkspaceLayout.for_workspace(Path.home()).memory
            / "lineage.jsonl")
    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for path in dict.fromkeys(paths):
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(raw, Mapping):
                continue
            item = {str(key): value for key, value in raw.items()}
            event_id = str(item.get("event_id") or "")
            if event_id and event_id in seen_ids:
                continue
            if event_id:
                seen_ids.add(event_id)
            records.append(item)
    target_operation = operation.strip().lower()
    target_action = action.strip().lower()
    target_status = status.strip().lower()
    target_memory = memory_id.strip()
    filtered: list[dict[str, Any]] = []
    for record in records:
        metadata = record.get("metadata")
        metadata_map = metadata if isinstance(metadata, Mapping) else {}
        record_action = str(record.get("action") or "")
        record_status = str(
            metadata_map.get("status")
            or (
                "failed" if record_action.endswith("_failed")
                else "blocked" if record_action.endswith("_blocked")
                else "ok"
            )
        )
        record["status"] = record_status
        if run_id and str(record.get("run_id") or "") != run_id:
            continue
        if session_id and str(record.get("session_id") or "") != session_id:
            continue
        if trace_id and str(record.get("trace_id") or "") != trace_id:
            continue
        if turn_id and str(record.get("turn_id") or "") != turn_id:
            continue
        if target_operation and str(record.get("operation") or "").lower() != target_operation:
            continue
        if target_action and record_action.lower() != target_action:
            continue
        if target_status and record_status.lower() != target_status:
            continue
        if target_memory:
            related = record.get("related_ids")
            related_values = (
                {str(item) for item in related}
                if isinstance(related, (list, tuple)) else set()
            )
            if not (
                str(record.get("memory_id") or "") == target_memory
                or str(record.get("subject_id") or "") == target_memory
                or str(record.get("candidate_id") or "") == target_memory
                or target_memory in related_values
            ):
                continue
        filtered.append(record)
    by_operation: dict[str, int] = {}
    by_status: dict[str, int] = {}
    failures = 0
    lifecycle_events = 0
    lifecycle_failures = 0
    lifecycle_by_action: dict[str, int] = {}
    trace_linked = 0
    step_linked = 0
    last_event_at = ""
    last_lifecycle_at = ""
    for record in filtered:
        operation_name = str(record.get("operation") or "")
        status_name = str(record.get("status") or "")
        by_operation[operation_name] = by_operation.get(operation_name, 0) + 1
        by_status[status_name] = by_status.get(status_name, 0) + 1
        if status_name in {"failed", "blocked", "partial"} or str(
            record.get("action") or ""
        ).endswith(("_failed", "_blocked")):
            failures += 1
        lifecycle = str(record.get("source") or "") == "memory_lifecycle" or str(
            record.get("action") or ""
        ) in {"decay", "archive", "block_reads", "quarantine"}
        if lifecycle:
            lifecycle_events += 1
            lifecycle_action = str(record.get("action") or "")
            lifecycle_by_action[lifecycle_action] = (
                lifecycle_by_action.get(lifecycle_action, 0) + 1)
            if status_name in {"failed", "blocked", "partial"} or (
                lifecycle_action.endswith(("_failed", "_blocked"))
            ):
                lifecycle_failures += 1
            at_value = str(record.get("at") or "")
            if at_value > last_lifecycle_at:
                last_lifecycle_at = at_value
        if str(record.get("trace_id") or ""):
            trace_linked += 1
        if _as_int(record.get("step")) > 0:
            step_linked += 1
        at_value = str(record.get("at") or "")
        if at_value > last_event_at:
            last_event_at = at_value
    reaper_state: dict[str, Any] = {}
    state_path = layout.memory_lifecycle_state
    if state_path.is_file():
        try:
            raw_state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            raw_state = {}
        if isinstance(raw_state, Mapping):
            reaper_state = {str(key): value for key, value in raw_state.items()}
    reverse = str(order or "desc").strip().lower() != "asc"
    filtered.sort(
        key=lambda item: (
            str(item.get("at") or ""), str(item.get("event_id") or "")),
        reverse=reverse,
    )
    capped = max(1, min(int(limit), 2_000))
    selected = filtered[:capped]
    return {
        "operations": selected,
        "count": len(selected),
        "total": len(filtered),
        "limit": capped,
        "order": "desc" if reverse else "asc",
        "filters": {
            "run_id": run_id,
            "session_id": session_id,
            "trace_id": trace_id,
            "turn_id": turn_id,
            "operation": operation,
            "action": action,
            "memory_id": memory_id,
            "status": status,
            "include_user": bool(include_user),
        },
        "reaper": reaper_state,
        "summary": {
            "by_operation": by_operation,
            "by_status": by_status,
            "failures": failures,
            "lifecycle_events": lifecycle_events,
            "lifecycle_failures": lifecycle_failures,
            "lifecycle_by_action": lifecycle_by_action,
            "trace_linked": trace_linked,
            "step_linked": step_linked,
            "last_event_at": last_event_at,
            "last_lifecycle_at": last_lifecycle_at,
        },
        "metadata": {
            "read_only_projection": True,
            "source": "memory_operation_ledger",
            "record_type": "memory_operation",
            "schema_version": 1,
            "content_free": True,
        },
        "view": view_metadata(
            view_kind="derived", schema_version="memory-operations-v1",
            source="memory_operation_ledger", event_cursor=0,
            event_count=len(filtered), truncated=len(selected) < len(filtered),
            derived=True, lossy=len(selected) < len(filtered),
            filters={
                "run_id": run_id, "session_id": session_id,
                "trace_id": trace_id, "turn_id": turn_id,
                "operation": operation, "action": action,
                "memory_id": memory_id, "status": status,
                "include_user": bool(include_user),
            }),
    }


def time_travel_report(
    workspace_root: Path,
    *,
    run_id: str = "",
    sequence: int | None = None,
) -> dict[str, object]:
    payload = build_time_travel_report(
        workspace_root, run_id=run_id, sequence=sequence)
    timeline = payload.get("timeline")
    cursor = max(
        (int(item.get("sequence") or 0) for item in timeline
         if isinstance(item, Mapping)), default=0) if isinstance(timeline, list) else 0
    payload["view"] = view_metadata(
        view_kind="canonical", schema_version="time-travel-v1",
        source=str(payload.get("source") or "recorded_timeline"),
        event_cursor=cursor, event_count=len(timeline) if isinstance(timeline, list) else 0,
        derived=False, lossy=False, canonical_source="recorded_timeline",
        filters={"run_id": run_id, "sequence": sequence})
    return payload


def time_travel_replay(
    workspace_root: Path,
    *,
    run_id: str = "",
    sequence: int | None = None,
) -> dict[str, object]:
    payload = replay_time_travel(
        workspace_root, run_id=run_id, sequence=sequence)
    replay_steps = payload.get("steps")
    payload["view"] = view_metadata(
        view_kind="derived", schema_version="time-travel-replay-v1",
        source="recorded_timeline", event_cursor=_as_int(payload.get("sequence")),
        event_count=len(replay_steps) if isinstance(replay_steps, list) else 0,
        derived=True, lossy=False, canonical_source="recorded_timeline",
        filters={"run_id": run_id, "sequence": sequence})
    return payload


def time_travel_fork(
    workspace_root: Path,
    *,
    run_id: str = "",
    sequence: int,
    edit: str = "",
    instruction: str = "",
) -> dict[str, object]:
    payload = create_time_travel_fork_plan(
        workspace_root, run_id=run_id, sequence=sequence,
        edit=edit, instruction=instruction)
    base_history = payload.get("base_history")
    payload["view"] = view_metadata(
        view_kind="derived", schema_version="time-travel-fork-v1",
        source="recorded_timeline", event_cursor=int(sequence),
        event_count=len(base_history) if isinstance(base_history, list) else 0,
        derived=True, lossy=True, canonical_source="recorded_timeline",
        filters={"run_id": run_id, "sequence": sequence})
    return payload


def time_travel_workspace_preview(
    workspace_root: Path,
    *,
    snapshot_id: str,
    include_diff: bool = True,
) -> dict[str, object]:
    payload = WorkspaceSnapshotStore(workspace_root).preview_restore(
        snapshot_id, include_diff=include_diff)
    payload["view"] = view_metadata(
        view_kind="derived", schema_version="workspace-restore-preview-v1",
        source="workspace_checkpoint", event_count=len(payload.get("restore_files") or []),
        truncated=len(payload.get("diffs") or {}) > 0,
        derived=True, lossy=False, canonical_source="workspace_checkpoint",
        filters={"snapshot_id": snapshot_id})
    return payload


def time_travel_workspace_restore(
    workspace_root: Path,
    *,
    snapshot_id: str,
    mode: str = "abort",
    force: bool = False,
    delete_extra: bool = False,
) -> dict[str, object]:
    payload = WorkspaceSnapshotStore(workspace_root).restore(
        snapshot_id, mode=mode, force=force, delete_extra=delete_extra)
    payload["view"] = view_metadata(
        view_kind="derived", schema_version="workspace-restore-v1",
        source="workspace_checkpoint",
        event_count=len(payload.get("restored") or []) + len(payload.get("merged") or []),
        derived=True, lossy=False, canonical_source="workspace_checkpoint",
        filters={"snapshot_id": snapshot_id, "mode": mode})
    return payload
