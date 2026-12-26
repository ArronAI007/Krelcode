"""Derive Task-Session-Turn links from authoritative JSONL events."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
from typing import Any

from krelcode.contracts.task_ledger import TaskSessionTurnIndex, TaskTurnLink


def build_task_session_turn_index(
    records: Sequence[Mapping[str, object]],
    *,
    links: Sequence[TaskTurnLink] = (),
) -> TaskSessionTurnIndex:
    """Build a read-only association index without rewriting JSONL.

    The existing event records remain authoritative. This projection only
    groups their stable identifiers and explicit allocation declarations.
    """

    grouped: dict[
        tuple[str, str, str, str], set[str]
    ] = {}
    shared_links: dict[
        tuple[str, str, str, str], TaskTurnLink
    ] = {}
    approval_starts: dict[str, tuple[float, str]] = {}
    approval_wait: dict[str, float] = {}
    for link in links:
        key = (
            link.business_task_id,
            link.runtime_execution_id,
            link.session_id,
            link.turn_id,
        )
        shared_links[key] = link
        grouped.setdefault(key, set()).update(link.call_ids)

    for raw in records:
        record = _record_fields(raw)
        business_task_id = record["business_task_id"]
        runtime_execution_id = record["runtime_execution_id"]
        if not business_task_id and not runtime_execution_id:
            continue
        session_id = record["session_id"]
        turn_id = record["turn_id"]
        task_key = business_task_id or runtime_execution_id
        if turn_id or task_key:
            key = (
                business_task_id,
                runtime_execution_id,
                session_id,
                turn_id,
            )
            calls = grouped.setdefault(key, set())
            if record["call_id"]:
                calls.add(record["call_id"])
        kind = record["event_type"]
        request_id = record["request_id"]
        timestamp = record["timestamp"]
        if kind == "approval_requested" and request_id:
            approval_starts[request_id] = (timestamp, task_key)
        elif kind == "approval_resolved" and request_id:
            started = approval_starts.pop(request_id, None)
            if started is not None:
                start_at, started_task = started
                selected = started_task or task_key
                approval_wait[selected] = (
                    approval_wait.get(selected, 0.0)
                    + max(0.0, timestamp - start_at)
                )

    derived = tuple(
        shared_links.get(key) or TaskTurnLink(
            business_task_id=key[0],
            runtime_execution_id=key[1],
            session_id=key[2],
            turn_id=key[3],
            call_ids=tuple(sorted(call_ids)),
        )
        for key, call_ids in sorted(
            grouped.items(), key=lambda item: item[0])
    )
    return TaskSessionTurnIndex(
        links=derived,
        approval_wait_by_task={
            key: round(value, 6)
            for key, value in approval_wait.items() if key
        },
        metadata={
            "source": "authoritative_session_jsonl",
            "jsonl_rewritten": False,
            "allocation_modes": [
                "exclusive",
                "by_turn",
                "explicit_share",
            ],
        },
    )


def load_task_session_turn_index(
    path: Path,
    *,
    links: Sequence[TaskTurnLink] = (),
) -> TaskSessionTurnIndex:
    """Read existing JSONL in place and derive its Task-Session index."""

    records: list[Mapping[str, object]] = []
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(raw, Mapping):
            records.append(raw)
    return build_task_session_turn_index(records, links=links)


def _record_fields(raw: Mapping[str, object]) -> dict[str, Any]:
    meta = raw.get("_event_log")
    meta = meta if isinstance(meta, Mapping) else {}
    nested = raw.get("session_event")
    nested = nested if isinstance(nested, Mapping) else {}
    event = nested.get("event")
    event = event if isinstance(event, Mapping) else {}

    def value(name: str) -> str:
        for source in (raw, meta, nested, event):
            item = source.get(name)
            if item not in (None, ""):
                return str(item).strip()
        return ""

    business_task_id = value("business_task_id")
    runtime_execution_id = (
        value("runtime_execution_id")
        or value("execution_id")
    )
    legacy_task_id = value("task_id")
    if not runtime_execution_id and legacy_task_id:
        runtime_execution_id = legacy_task_id
    try:
        timestamp = float(str(
            raw.get("ts") or meta.get("timestamp") or 0.0))
    except (TypeError, ValueError):
        timestamp = 0.0
    return {
        "business_task_id": business_task_id,
        "runtime_execution_id": runtime_execution_id,
        "session_id": value("session_id"),
        "turn_id": value("turn_id"),
        "call_id": value("call_id"),
        "request_id": value("request_id"),
        "event_type": value("event_type") or value("type"),
        "timestamp": max(0.0, timestamp),
    }


__all__ = [
    "build_task_session_turn_index",
    "load_task_session_turn_index",
]
