"""Optional derived-view runtime hooks for the local Knowledge index."""

from __future__ import annotations

import time
from typing import Mapping


def start_derived_job(
    runtime: object | None,
    *,
    view_id: str,
    payload: Mapping[str, object],
) -> str:
    enqueue = getattr(runtime, "enqueue", None)
    claim = getattr(runtime, "claim", None)
    if not callable(enqueue):
        return ""
    try:
        job = enqueue(
            view_id=view_id,
            kind="knowledge_index",
            source_watermark=f"pending:{time.time_ns()}",
            idempotency_key=f"knowledge:{time.time_ns()}",
            payload=payload,
        )
        if callable(claim):
            claimed = claim(limit=1, job_id=getattr(job, "job_id", ""))
            if claimed:
                return str(getattr(claimed[0], "job_id", ""))
        return str(getattr(job, "job_id", ""))
    except Exception:
        return ""


def finish_derived_job(
    runtime: object | None,
    job_id: str,
    *,
    failed: bool,
) -> None:
    if not job_id:
        return
    method = getattr(runtime, "fail" if failed else "complete", None)
    if not callable(method):
        return
    try:
        if failed:
            method(job_id, "knowledge-index-degraded")
        else:
            method(job_id)
    except Exception:
        pass


def record_read(runtime: object | None, decision: object) -> None:
    method = getattr(runtime, "record_read", None)
    if callable(method):
        try:
            method(decision)
        except Exception:
            pass


def derived_metrics(
    runtime: object | None,
    *,
    view_id: str,
) -> dict[str, object]:
    metrics = getattr(runtime, "metrics", None)
    if callable(metrics):
        value = metrics(view_id=view_id)
        to_dict = getattr(value, "to_dict", None)
        if callable(to_dict):
            return dict(to_dict())
    return {}


def register_watermark(runtime: object | None, watermark: object) -> None:
    method = getattr(runtime, "register_watermark", None)
    if callable(method):
        try:
            method(watermark)
        except Exception:
            pass


__all__ = [
    "derived_metrics",
    "finish_derived_job",
    "record_read",
    "register_watermark",
    "start_derived_job",
]
