"""Project child Agent events into bounded interactive feed entries."""

from __future__ import annotations

import json
from typing import Dict, Optional, Tuple

from ..core.events import (
    ContextCompressed,
    ErrorOccurred,
    LLMStreamDelta,
    LLMThinkingDelta,
    LLMAttemptCompleted,
    QueryPhaseChanged,
    RunCancelled,
    RunFinished,
    RunStarted,
    StepStarted,
    ToolCallCompleted,
    ToolCallStarted,
    ToolOutputDelta,
    ToolProgress,
    UserSteered,
)


def project_feed_event(
    event: object,
) -> Optional[Tuple[str, str, Dict[str, object]]]:
    """Return ``(kind, text, data)`` for one user-visible child event."""
    if isinstance(event, RunStarted):
        return "user_message", event.user_input, {
            "turn_id": event.turn_id, "session_id": event.session_id}
    if isinstance(event, StepStarted):
        return "step_started", f"step {event.step}", {"step": event.step}
    if isinstance(event, LLMAttemptCompleted):
        return "llm_completed", f"chat {event.model}", {
            "call_id": event.call_id,
            "attempt_id": event.attempt_id,
            "attempt_index": event.attempt_index,
            "provider": event.provider,
            "model": event.model,
            "requested_model": event.requested_model,
            "outcome": event.outcome,
            "started_at": event.started_at,
            "finished_at": event.finished_at,
            "ttft_ms": event.ttft_ms,
            "total_duration_ms": event.total_duration_ms,
            "input_tokens": event.input_tokens,
            "output_tokens": event.output_tokens,
            "cache_read_tokens": event.cache_read_tokens,
            "cache_creation_tokens": event.cache_creation_tokens,
            "usage_source": event.usage_source,
            "settlement_status": event.settlement_status,
            "actual_cost_usd": event.actual_cost_usd,
            "error_kind": event.error_kind,
            "recovery_action": event.recovery_action,
        }
    if isinstance(event, QueryPhaseChanged):
        return "phase", event.detail or event.phase, {"phase": event.phase}
    if isinstance(event, LLMStreamDelta):
        return "assistant_delta", event.text, {}
    if isinstance(event, LLMThinkingDelta):
        return "thinking_delta", event.text, {}
    if isinstance(event, ToolCallStarted):
        args = json.dumps(
            event.tool_call.arguments, ensure_ascii=False, sort_keys=True)
        return "tool_started", f"{event.tool_call.name} {args}", {
            "tool_call_id": event.tool_call.id,
            "tool_name": event.tool_call.name,
            "arguments": event.tool_call.arguments,
        }
    if isinstance(event, ToolProgress):
        return "tool_progress", event.message, {
            "tool_call_id": event.tool_call_id,
            "tool_name": event.tool_name,
            **dict(event.data),
        }
    if isinstance(event, ToolOutputDelta):
        return "tool_output", event.text, {
            "tool_call_id": event.tool_call_id,
            "tool_name": event.tool_name,
            "stream": event.stream,
        }
    if isinstance(event, ToolCallCompleted):
        return "tool_completed", event.content, {
            "tool_call_id": event.tool_call.id,
            "tool_name": event.tool_call.name,
            "is_error": event.is_error,
            **dict(event.data),
            "execution": dict(event.execution),
            "diagnostics": dict(event.diagnostics),
            "source_timestamp": event.source_timestamp,
            "observed_at": event.observed_at,
        }
    if isinstance(event, RunFinished):
        return "run_finished", event.final_text, {"turn_id": event.turn_id}
    if isinstance(event, RunCancelled):
        return "run_cancelled", event.reason, {"turn_id": event.turn_id}
    if isinstance(event, UserSteered):
        return "user_steered", event.text, {}
    if isinstance(event, ContextCompressed):
        return "context_compressed", "history compressed", {
            "before_tokens": event.before_tokens,
            "after_tokens": event.after_tokens,
            "strategy": event.strategy,
            "summary_source": event.summary_source,
            "generation": event.generation,
            "high_watermark_tokens": event.high_watermark_tokens,
            "low_watermark_tokens": event.low_watermark_tokens,
            "source_savings": dict(event.source_savings),
            "checkpoint_id": event.checkpoint_id,
            "summary_attempt": dict(event.summary_attempt),
        }
    if isinstance(event, ErrorOccurred):
        return "error", event.error, {"context": event.context}
    return None


__all__ = ["project_feed_event"]
