"""Stream-json projections for Memory governance events."""

from __future__ import annotations

from typing import Any

from krelcode.core.events import AgentEvent
from krelcode.core.context_events import MemoryCandidateObserved, MemoryGovernanceChanged, MemoryLoaded, MemoryWritten


def memory_event_payload(event: AgentEvent) -> dict[str, Any] | None:
    if isinstance(event, MemoryLoaded):
        return {
            "type": "memory",
            "subtype": "loaded",
            "event": "memory_loaded",
            "entry_ids": list(event.entry_ids),
            "scope_counts": dict(event.scope_counts),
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
        return {
            "type": "memory",
            "subtype": "candidate",
            "event": "memory_candidate",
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
        return {
            "type": "memory",
            "subtype": "written",
            "event": "memory_written",
            "memory_id": event.memory_id,
            "action": event.action,
            "scope": event.scope,
            "kind": event.kind,
            "tokens": event.tokens,
            "source": event.source,
            "candidate_id": event.candidate_id,
            "previous_memory_id": event.previous_memory_id,
            "reason": event.reason,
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
    if isinstance(event, MemoryGovernanceChanged):
        return {
            "type": "memory",
            "subtype": "governance_changed",
            "event": "memory_governance_changed",
            "memory_id": event.memory_id,
            "action": event.action,
            "scope": event.scope,
            "kind": event.kind,
            "previous_revision": event.previous_revision,
            "revision": event.revision,
            "tombstone_ids": list(event.tombstone_ids),
            "affected_ids": list(event.affected_ids),
            "reason": event.reason,
            "policy_version": event.policy_version,
            "operator": event.operator,
            "index_latency_ms": event.index_latency_ms,
            "source": event.source,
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
    return None


__all__ = ["memory_event_payload"]
