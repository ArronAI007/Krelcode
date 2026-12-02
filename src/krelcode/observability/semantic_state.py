"""Shared state helpers for canonical Agent semantic traces."""

from __future__ import annotations

from typing import Mapping

from ..contracts.agent_semantics import AgentSemanticKind, AgentSemanticStatus
from .models import EventEnvelope


def semantic_event_time(event: EventEnvelope) -> float:
    return float(
        event.source_timestamp
        or event.observed_at
        or event.timestamp
        or 0.0)


def semantic_status(value: str) -> AgentSemanticStatus:
    normalized = str(value or "").strip().lower()
    if normalized in {"completed", "success", "succeeded", "ok", "ready"}:
        return AgentSemanticStatus.SUCCEEDED
    if normalized in {"denied", "blocked"}:
        return AgentSemanticStatus.DENIED
    if normalized in {"failed", "failure", "error", "killed"}:
        return AgentSemanticStatus.FAILED
    if normalized in {"cancelled", "canceled"}:
        return AgentSemanticStatus.CANCELLED
    if normalized in {"interrupted", "stopped"}:
        return AgentSemanticStatus.INTERRUPTED
    if normalized in {"waiting", "pending", "queued"}:
        return AgentSemanticStatus.WAITING
    return AgentSemanticStatus.UNKNOWN


def semantic_tool_status(
    execution: Mapping[str, object],
    payload: Mapping[str, object],
) -> AgentSemanticStatus:
    if bool(payload.get("is_error")):
        return AgentSemanticStatus.FAILED
    return semantic_status(str(execution.get("status") or "success"))


def tool_semantic_kind(tool_name: str) -> AgentSemanticKind | None:
    normalized = str(tool_name or "").lower()
    if "knowledge" in normalized or "retrieval" in normalized:
        return AgentSemanticKind.RETRIEVAL
    if normalized.startswith("memory") or "memory_" in normalized:
        return AgentSemanticKind.MEMORY
    return None


__all__ = [
    "semantic_event_time",
    "semantic_status",
    "semantic_tool_status",
    "tool_semantic_kind",
]
