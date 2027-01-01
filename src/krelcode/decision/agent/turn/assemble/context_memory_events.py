"""Narrow helpers for Memory governance observability in Context turns."""

from __future__ import annotations

from typing import Awaitable, Mapping, Protocol, Tuple

from krelcode.contracts.memory_governance import MemoryAccessGrant
from krelcode.contracts.runtime_ports import RuntimeSnapshot
from krelcode.core.context_usage import ContextUsageSnapshot
from krelcode.core.events import AgentEvent
from krelcode.core.context_events import MemoryLoaded
from krelcode.core.trace_spans import current_execution_trace_context
from ...context.context_source import ContextAssembly
from ...context.context_turn_observability import memory_selection


class MemoryEventHost(Protocol):
    def _emit(self, event: AgentEvent) -> Awaitable[None]: ...


def runtime_memory_access(
    runtime: RuntimeSnapshot,
) -> MemoryAccessGrant | None:
    grant = runtime.capability_grant
    return grant.memory_access if grant is not None else None


def memory_loaded_event(
    *,
    context_snapshot: ContextUsageSnapshot,
    memory_ids: Tuple[str, ...],
    memory_scopes: Mapping[str, int],
    memory_tokens: int,
    principal_id: str,
    retrieval_ms: float = 0.0,
    status: str = "ok",
) -> MemoryLoaded:
    context = current_execution_trace_context()
    return MemoryLoaded(
        entry_ids=memory_ids,
        scope_counts=tuple(sorted(memory_scopes.items())),
        tokens=memory_tokens,
        request_hash=(
            context_snapshot.request_digest
            or context_snapshot.full_hash),
        principal_id=principal_id,
        retrieval_ms=retrieval_ms,
        status=status,
        read_kind="context_index",
        result_count=len(memory_ids),
        turn_id=context.turn_id,
        step=context.step,
        session_id=context.session_id,
        run_id=context.run_id,
        task_id=context.task_id,
        agent_id=context.agent_id,
        trace_id=context.trace_id,
        span_id=context.span_id,
        parent_span_id=context.parent_span_id,
    )


async def emit_memory_loaded(
    host: MemoryEventHost,
    *,
    context_assembly: ContextAssembly,
    context_snapshot: ContextUsageSnapshot,
    principal_id: str,
) -> None:
    (
        memory_ids,
        memory_scopes,
        memory_tokens,
        retrieval_ms,
        status,
    ) = memory_selection(context_assembly)
    if memory_ids or memory_scopes or memory_tokens:
        await host._emit(memory_loaded_event(
            context_snapshot=context_snapshot,
            memory_ids=memory_ids,
            memory_scopes=memory_scopes,
            memory_tokens=memory_tokens,
            principal_id=principal_id,
            retrieval_ms=retrieval_ms,
            status=status,
        ))


__all__ = [
    "emit_memory_loaded",
    "memory_loaded_event",
    "runtime_memory_access",
]
