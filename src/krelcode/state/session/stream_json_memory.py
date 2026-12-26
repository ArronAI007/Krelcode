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
        }
    return None


__all__ = ["memory_event_payload"]
