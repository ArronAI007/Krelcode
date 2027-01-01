"""Content-light audit facts for model, retrieval, memory and subagents."""

from __future__ import annotations

from typing import Any, Dict, Optional

from krelcode.contracts.content_capture import ContentCapturePolicy
from krelcode.core.events import AcceptanceEvaluated, LLMAttemptCompleted, LLMResponseReceived, RunFailed, SubagentFeedUpdated, SubagentFinished, SubagentSpawned, SubagentStateChanged
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import KnowledgeLoaded, MemoryCandidateObserved, MemoryLoaded, MemoryWritten
from krelcode.core.redact import SecretRedactor
from .audit_events import redact_value, safe_text


def extended_audit_record(
    event: AgentEvent,
    redactor: SecretRedactor,
    capture: ContentCapturePolicy,
) -> Optional[tuple[str, Dict[str, Any]]]:
    """Return audit facts not owned by the base compliance projection."""

    if isinstance(event, LLMAttemptCompleted):
        return "model_attempt", {
            "call_id": event.call_id,
            "attempt_id": event.attempt_id,
            "attempt_index": event.attempt_index,
            "provider": event.provider,
            "model": event.model,
            "requested_model": event.requested_model,
            "logical_model": event.logical_model,
            "model_version": event.model_version,
            "endpoint_id": event.endpoint_id,
            "route_decision_id": event.route_decision_id,
            "route_tier": event.route_tier,
            "outcome": event.outcome,
            "started_at": event.started_at,
            "finished_at": event.finished_at,
            "ttft_ms": event.ttft_ms,
            "total_duration_ms": event.total_duration_ms,
            "usage_source": event.usage_source,
            "settlement_status": event.settlement_status,
            "input_tokens": event.input_tokens,
            "output_tokens": event.output_tokens,
            "cache_read_tokens": event.cache_read_tokens,
            "cache_creation_tokens": event.cache_creation_tokens,
            "actual_cost_usd": event.actual_cost_usd,
            "price_version": event.price_version,
            "error_type": event.error_type,
            "error_kind": event.error_kind,
            "recovery_action": event.recovery_action,
            "termination": event.termination,
        }
    if isinstance(event, LLMResponseReceived):
        text = event.message.content or ""
        tool_calls = [
            {
                "id": str(call.id or ""),
                "name": str(call.name or ""),
            }
            for call in tuple(event.message.tool_calls or ())
        ]
        return "model_response", {
            "call_id": event.call_id,
            "attempt_id": event.attempt_id,
            "role": event.message.role,
            "content_chars": len(text),
            "content": (
                safe_text(text, redactor=redactor)
                if capture.allows("model_output") else ""
            ),
            "tool_calls": tool_calls,
            "usage": dict(event.usage),
        }
    if isinstance(event, KnowledgeLoaded):
        return "retrieval_loaded", {
            "document_ids": list(event.document_ids),
            "chunk_ids": list(event.chunk_ids),
            "sources": list(event.sources),
            "scope_counts": [
                {"scope": scope, "count": count}
                for scope, count in event.scope_counts
            ],
            "tokens": event.tokens,
            "query_digest": event.query_digest,
            "query_chars": event.query_chars,
            "retrieval_ms": event.retrieval_ms,
            "status": event.status,
        }
    if isinstance(event, MemoryLoaded):
        return "memory_loaded", {
            "entry_ids": list(event.entry_ids),
            "scope_counts": [
                {"scope": scope, "count": count}
                for scope, count in event.scope_counts
            ],
            "tokens": event.tokens,
            "source": event.source,
            "request_hash": event.request_hash,
            "principal_id": event.principal_id,
            "retrieval_ms": event.retrieval_ms,
            "status": event.status,
            "read_kind": event.read_kind,
            "result_count": event.result_count,
            "query_digest": event.query_digest,
            "query_chars": event.query_chars,
            "turn_id": event.turn_id,
            "step": event.step,
            "session_id": event.session_id,
            "run_id": event.run_id,
            "task_id": event.task_id,
            "agent_id": event.agent_id,
            "trace_id": event.trace_id,
            "span_id": event.span_id,
        }
    if isinstance(event, MemoryCandidateObserved):
        return "memory_candidate", {
            "candidate_id": event.candidate_id,
            "status": event.status,
            "trigger": event.trigger,
            "confidence": event.confidence,
            "conflict_count": event.conflict_count,
            "digest": event.digest,
            "source": event.source,
            "turn_id": event.turn_id,
            "step": event.step,
            "session_id": event.session_id,
            "run_id": event.run_id,
            "task_id": event.task_id,
            "agent_id": event.agent_id,
            "trace_id": event.trace_id,
            "span_id": event.span_id,
        }
    if isinstance(event, MemoryWritten):
        return "memory_written", {
            "memory_id": event.memory_id,
            "action": event.action,
            "scope": event.scope,
            "kind": event.kind,
            "tokens": event.tokens,
            "source": event.source,
            "candidate_id": event.candidate_id,
            "previous_memory_id": event.previous_memory_id,
            "reason": safe_text(event.reason, redactor=redactor),
            "index_latency_ms": event.index_latency_ms,
            "confidence": event.confidence,
            "ttl_seconds": event.ttl_seconds,
            "valid_to": event.valid_to,
            "expires_at": event.expires_at,
            "memory_type": event.memory_type,
            "origin": event.origin,
            "stability_layer": event.stability_layer,
            "sensitivity": event.sensitivity,
            "turn_id": event.turn_id,
            "step": event.step,
            "session_id": event.session_id,
            "run_id": event.run_id,
            "task_id": event.task_id,
            "agent_id": event.agent_id,
            "trace_id": event.trace_id,
            "span_id": event.span_id,
        }
    if isinstance(event, SubagentSpawned):
        return "subagent_spawned", {
            "agent_id": event.agent_id,
            "definition": event.definition,
            "delegation_id": event.delegation_id,
            "parent_task_id": event.parent_task_id,
            "parent_turn_id": event.parent_turn_id,
            "parent_session_id": event.parent_session_id,
            "parent_tool_call_id": event.parent_tool_call_id,
            "relation_kind": event.relation_kind,
            "responsibility_owner": event.responsibility_owner,
            "contract_hash": event.contract_hash,
            "task_chars": len(event.task),
            "task": (
                safe_text(event.task, redactor=redactor)
                if capture.allows("prompt") else ""
            ),
        }
    if isinstance(event, SubagentStateChanged):
        return "subagent_state_changed", {
            "agent_id": event.agent_id,
            "status": event.status,
            "reason": safe_text(event.reason, redactor=redactor),
            "delegation_id": event.delegation_id,
            "responsibility_owner": event.responsibility_owner,
        }
    if isinstance(event, SubagentFinished):
        return "subagent_finished", {
            "agent_id": event.agent_id,
            "status": event.status,
            "delegation_id": event.delegation_id,
            "accepted": event.accepted,
            "responsibility_owner": event.responsibility_owner,
            "preview_chars": len(event.preview),
            "preview": (
                safe_text(event.preview, redactor=redactor)
                if capture.allows("model_output") else ""
            ),
        }
    if isinstance(event, SubagentFeedUpdated):
        return "subagent_feed", {
            "agent_id": event.agent_id,
            "sequence": event.sequence,
            "kind": event.kind,
            "text_chars": len(event.text),
            "data_keys": sorted(str(key) for key in event.data),
        }
    if isinstance(event, AcceptanceEvaluated):
        return "acceptance_evaluated", {
            "acceptance": (
                redact_value(dict(event.acceptance), redactor)
                if capture.allows("tool_results") else {}
            ),
            "passed": event.acceptance.get("passed"),
            "verifier_id": event.acceptance.get("verifier_id"),
        }
    if isinstance(event, RunFailed):
        return "run_failed", {
            "reason": safe_text(event.reason, redactor=redactor),
            "termination": event.termination,
            "detail": (
                safe_text(event.detail, redactor=redactor)
                if capture.allows("model_output") else ""
            ),
            "unfinished": (
                redact_value(dict(event.unfinished), redactor)
                if capture.allows("tool_results") else {}
            ),
        }
    return None


__all__ = ["extended_audit_record"]
