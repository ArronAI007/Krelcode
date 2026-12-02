"""Compaction semantic trace projection."""

from __future__ import annotations

from typing import Any, Mapping

from ..contracts.agent_semantics import AgentSemanticKind, AgentSemanticStatus
from .models import EventEnvelope
from .semantic_state import semantic_status


def consume_compaction_event(
    builder: Any,
    event: EventEnvelope,
    at: float,
) -> bool:
    if event.name != "context_compressed":
        return False
    payload = event.payload
    attempt = payload.get("summary_attempt")
    attempt = attempt if isinstance(attempt, Mapping) else {}
    started = float(attempt.get("started_at") or at)
    compaction = builder._add(
        builder._span_id("compaction", event.event_id),
        builder._active_parent(),
        AgentSemanticKind.COMPACTION,
        event.name.replace("_", "."),
        started,
        event,
        {
            key: payload[key]
            for key in (
                "before_tokens", "after_tokens", "strategy",
                "summary_source", "generation", "checkpoint_id",
            )
            if key in payload
        },
        input_summary=f"{payload.get('before_tokens', 0)} tokens",
        output_summary=f"{payload.get('after_tokens', 0)} tokens",
    )
    if attempt:
        llm = builder._add(
            builder._span_id(
                "llm",
                "compact:" + str(attempt.get("attempt_id") or event.event_id),
            ),
            compaction.span_id,
            AgentSemanticKind.LLM,
            f"chat {attempt.get('model') or 'summary model'}",
            float(attempt.get("started_at") or started),
            event,
            dict(attempt),
            input_summary="context summary prompt",
            output_summary="context summary",
            error=str(attempt.get("error_kind") or ""),
        )
        llm.close(
            float(attempt.get("finished_at") or at),
            semantic_status(str(attempt.get("outcome") or "")),
            source_event_id=event.event_id,
        )
    compaction.close(
        max(at, float(attempt.get("finished_at") or at)),
        AgentSemanticStatus.SUCCEEDED,
        source_event_id=event.event_id,
    )
    return True


__all__ = ["consume_compaction_event"]
