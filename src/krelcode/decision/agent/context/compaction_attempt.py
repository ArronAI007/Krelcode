"""Capture the model attempt used by context compaction."""

from __future__ import annotations

from typing import Dict


def compaction_attempt_keys(llm: object) -> set[str]:
    metrics = getattr(llm, "metrics", None)
    attempts = getattr(metrics, "attempts", ())
    if not isinstance(attempts, (list, tuple)):
        return set()
    return {
        str(getattr(item, "attempt_id", "") or getattr(item, "call_id", ""))
        for item in attempts
        if str(getattr(item, "attempt_id", "") or getattr(item, "call_id", ""))
    }


def compaction_summary_attempt(
    llm: object,
    before: set[str],
) -> Dict[str, object]:
    metrics = getattr(llm, "metrics", None)
    attempts = getattr(metrics, "attempts", ())
    if not isinstance(attempts, (list, tuple)):
        return {}
    fresh = [
        item for item in attempts
        if str(getattr(item, "attempt_id", "") or "") not in before
    ]
    if not fresh:
        return {}
    attempt = fresh[-1]
    return {
        "call_id": str(getattr(attempt, "call_id", "") or ""),
        "attempt_id": str(getattr(attempt, "attempt_id", "") or ""),
        "attempt_index": int(getattr(attempt, "attempt_index", 0) or 0),
        "provider": str(getattr(attempt, "provider", "") or ""),
        "model": str(getattr(attempt, "model", "") or ""),
        "requested_model": str(
            getattr(attempt, "requested_model", "") or ""),
        "outcome": str(getattr(attempt, "outcome", "") or ""),
        "started_at": float(getattr(attempt, "started_at", 0.0) or 0.0),
        "finished_at": float(getattr(attempt, "finished_at", 0.0) or 0.0),
        "ttft_ms": getattr(attempt, "ttft_ms", None),
        "total_duration_ms": float(
            getattr(attempt, "total_duration_ms", 0.0) or 0.0),
        "input_tokens": int(getattr(attempt, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(attempt, "output_tokens", 0) or 0),
        "cache_read_tokens": int(
            getattr(attempt, "cache_read_tokens", 0) or 0),
        "cache_creation_tokens": int(
            getattr(attempt, "cache_creation_tokens", 0) or 0),
        "usage_source": str(getattr(attempt, "usage_source", "") or ""),
        "settlement_status": str(
            getattr(attempt, "settlement_status", "") or ""),
        "actual_cost_usd": float(
            getattr(attempt, "actual_cost_usd", 0.0) or 0.0),
        "error_kind": str(getattr(attempt, "error_kind", "") or ""),
        "recovery_action": str(
            getattr(attempt, "recovery_action", "") or ""),
    }


__all__ = ["compaction_attempt_keys", "compaction_summary_attempt"]
