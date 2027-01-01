"""Dedicated, content-free, append-only ledger for memory operations.

Every read/write/delete/governance operation is recorded as a first-class
structured JSONL record, separate from ordinary logs, with trace/step context
and write metadata (source, confidence, TTL/expiry). Memory bodies never enter
this ledger.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, TypedDict, cast

from krelcode.core.events import AgentEvent
from krelcode.core.context_events import (
    MemoryCandidateObserved,
    MemoryGovernanceChanged,
    MemoryLoaded,
    MemoryWritten,
)
from krelcode.core.file_lock import InterProcessFileLock
from krelcode.core.trace_ids import new_trace_seed
from krelcode.core.trace_spans import (
    ExecutionTraceContext,
    current_execution_trace_context,
)
from .memory_time_utils import parse_memory_timestamp
MAX_LINEAGE_FIELD_CHARS = 256
MAX_LINEAGE_RECORDS = 20_000
LEDGER_SCHEMA_VERSION = 1
DELETE_ACTIONS = frozenset({
    "removed", "deleted", "forgotten", "revoked", "invalidated",
})
def _text(value: object, limit: int = MAX_LINEAGE_FIELD_CHARS) -> str:
    return " ".join(str(value or "").split())[:limit]
def _optional_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    try:
        return max(0.0, float(str(value)))
    except (TypeError, ValueError):
        return None
def _int(value: object) -> int:
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0
class EntryOperationFields(TypedDict):
    confidence: float
    ttl_seconds: float | None
    valid_to: str
    expires_at: float | None
    memory_type: str
    origin: str
    stability_layer: str
    sensitivity: str
@dataclass(frozen=True)
class MemoryLineageEvent:
    event_id: str
    at: str
    action: str
    subject_id: str
    memory_id: str = ""
    candidate_id: str = ""
    scope: str = ""
    kind: str = ""
    revision: int = 0
    source: str = ""
    principal_id: str = ""
    request_hash: str = ""
    related_ids: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)
    schema_version: int = LEDGER_SCHEMA_VERSION
    record_type: str = "memory_operation"
    operation: str = ""
    trace_id: str = ""
    span_id: str = ""
    parent_span_id: str = ""
    turn_id: str = ""
    step: int = 0
    session_id: str = ""
    run_id: str = ""
    task_id: str = ""
    agent_id: str = ""
    confidence: float | None = None
    ttl_seconds: float | None = None
    valid_to: str = ""
    expires_at: float | None = None
    memory_type: str = ""
    origin: str = ""
    stability_layer: str = ""
    sensitivity: str = ""
    read_kind: str = ""
    query_digest: str = ""
    query_chars: int = 0
    result_count: int = 0
    def __post_init__(self) -> None:
        for name in (
            "event_id", "at", "action", "subject_id", "memory_id",
            "candidate_id", "scope", "kind", "source", "principal_id",
            "request_hash", "record_type", "operation", "trace_id",
            "span_id", "parent_span_id", "turn_id", "session_id",
            "run_id", "task_id", "agent_id", "valid_to", "memory_type",
            "origin", "stability_layer", "sensitivity", "read_kind",
            "query_digest",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name), 512))
        object.__setattr__(self, "schema_version", _int(self.schema_version))
        object.__setattr__(self, "revision", _int(self.revision))
        object.__setattr__(self, "step", _int(self.step))
        object.__setattr__(self, "query_chars", _int(self.query_chars))
        object.__setattr__(self, "result_count", _int(self.result_count))
        object.__setattr__(
            self, "related_ids",
            tuple(dict.fromkeys(
                item for raw in self.related_ids
                if (item := _text(raw))
            )),
        )
        object.__setattr__(self, "confidence", _optional_float(self.confidence))
        object.__setattr__(
            self, "ttl_seconds", _optional_float(self.ttl_seconds))
        object.__setattr__(
            self, "expires_at", _optional_float(self.expires_at))
        object.__setattr__(self, "metadata", dict(self.metadata))
        if not self.operation:
            if self.action in {"recalled", "read"}:
                operation = "read"
            elif self.action in DELETE_ACTIONS:
                operation = "delete"
            elif self.action in {"candidate_observed"}:
                operation = "candidate"
            elif self.action in {
                "corrected", "classified", "restored", "pinned",
                "unpinned", "account", "governance",
            }:
                operation = "governance"
            else:
                operation = "write"
            object.__setattr__(self, "operation", operation)
    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "record_type": self.record_type,
            "event_id": self.event_id,
            "at": self.at,
            "action": self.action,
            "operation": self.operation,
            "subject_id": self.subject_id,
            "memory_id": self.memory_id,
            "candidate_id": self.candidate_id,
            "scope": self.scope,
            "kind": self.kind,
            "memory_type": self.memory_type,
            "origin": self.origin,
            "stability_layer": self.stability_layer,
            "sensitivity": self.sensitivity,
            "revision": self.revision,
            "source": self.source,
            "confidence": self.confidence,
            "ttl_seconds": self.ttl_seconds,
            "valid_to": self.valid_to,
            "expires_at": self.expires_at,
            "principal_id": self.principal_id,
            "request_hash": self.request_hash,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "turn_id": self.turn_id,
            "step": self.step,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "read_kind": self.read_kind,
            "query_digest": self.query_digest,
            "query_chars": self.query_chars,
            "result_count": self.result_count,
            "related_ids": list(self.related_ids),
            "metadata": dict(self.metadata),
        }
    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MemoryLineageEvent":
        related = raw.get("related_ids")
        metadata = raw.get("metadata")
        return cls(
            event_id=str(raw.get("event_id") or ""),
            at=str(raw.get("at") or ""),
            action=str(raw.get("action") or ""),
            subject_id=str(raw.get("subject_id") or ""),
            memory_id=str(raw.get("memory_id") or ""),
            candidate_id=str(raw.get("candidate_id") or ""),
            scope=str(raw.get("scope") or ""),
            kind=str(raw.get("kind") or ""),
            revision=_int(raw.get("revision")),
            source=str(raw.get("source") or ""),
            principal_id=str(raw.get("principal_id") or ""),
            request_hash=str(raw.get("request_hash") or ""),
            related_ids=tuple(
                str(item) for item in related
                if isinstance(item, str)
            ) if isinstance(related, list) else (),
            metadata=(
                dict(metadata)
                if isinstance(metadata, Mapping) else {}
            ),
            schema_version=_int(raw.get("schema_version") or LEDGER_SCHEMA_VERSION),
            record_type=str(raw.get("record_type") or "memory_operation"),
            operation=str(raw.get("operation") or ""),
            trace_id=str(raw.get("trace_id") or ""),
            span_id=str(raw.get("span_id") or ""),
            parent_span_id=str(raw.get("parent_span_id") or ""),
            turn_id=str(raw.get("turn_id") or ""),
            step=_int(raw.get("step")),
            session_id=str(raw.get("session_id") or ""),
            run_id=str(raw.get("run_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            confidence=_optional_float(raw.get("confidence")),
            ttl_seconds=_optional_float(raw.get("ttl_seconds")),
            valid_to=str(raw.get("valid_to") or ""),
            expires_at=_optional_float(raw.get("expires_at")),
            memory_type=str(raw.get("memory_type") or ""),
            origin=str(raw.get("origin") or ""),
            stability_layer=str(raw.get("stability_layer") or ""),
            sensitivity=str(raw.get("sensitivity") or ""),
            read_kind=str(raw.get("read_kind") or ""),
            query_digest=str(raw.get("query_digest") or ""),
            query_chars=_int(raw.get("query_chars")),
            result_count=_int(raw.get("result_count")),
        )
class MemoryLineageStore:
    """Persist bounded structured operation records without memory body text."""
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
    def append(self, event: MemoryLineageEvent) -> MemoryLineageEvent:
        if not event.subject_id:
            raise ValueError("MemoryLineageEvent 缺少 subject_id")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            event.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        lock = InterProcessFileLock(
            self.path.with_name(self.path.name + ".lock"))
        with self._lock, lock:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(payload + "\n")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self._trim_if_needed()
        return event
    def records(self) -> tuple[MemoryLineageEvent, ...]:
        if not self.path.is_file():
            return ()
        output: list[MemoryLineageEvent] = []
        try:
            with self.path.open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        raw = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(raw, Mapping):
                        output.append(MemoryLineageEvent.from_dict(raw))
        except OSError:
            return ()
        return tuple(output)
    def trace(self, identity: str) -> tuple[MemoryLineageEvent, ...]:
        target = str(identity or "").strip()
        if not target:
            return ()
        records = self.records()
        candidate_ids = {
            item.candidate_id
            for item in records
            if item.candidate_id
            and (item.memory_id == target or item.subject_id == target)
        }
        selected = [
            item for item in records
            if item.memory_id == target
            or item.subject_id == target
            or item.candidate_id in candidate_ids
            or target in item.related_ids
        ]
        return tuple(sorted(
            selected,
            key=lambda item: (item.at, item.event_id),
        )[-200:])
    def latency_summary(self) -> dict[str, object]:
        writes: list[float] = []
        revocations: list[float] = []
        for event in self.records():
            raw = event.metadata.get("index_latency_ms")
            try:
                latency = max(0.0, float(str(raw or 0)))
            except (TypeError, ValueError):
                continue
            if latency <= 0:
                continue
            if event.action in {"revoked", "deleted", "quarantined"}:
                revocations.append(latency)
            elif event.action in {
                "added", "corrected", "classified", "restored",
                "pinned", "unpinned", "accepted", "migrated",
            }:
                writes.append(latency)
        return {
            "diagnostic_write_samples": len(writes),
            "write_index_latency_ms": _latency_percentiles(writes),
            "revocation_samples": len(revocations),
            "revocation_propagation_ms": _latency_percentiles(revocations),
        }
    def _trim_if_needed(self) -> None:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(lines) <= MAX_LINEAGE_RECORDS:
            return
        retained = lines[-MAX_LINEAGE_RECORDS:]
        temp = self.path.with_name(
            f".{self.path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            temp.write_text("\n".join(retained) + "\n", encoding="utf-8")
            temp.replace(self.path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
class MemoryLineageRecorder:
    """Record memory operations as dedicated, structured first-class records."""
    on_operation: Any = None
    def __init__(self, path: Path, *, user_path: Path | None = None) -> None:
        self.store = MemoryLineageStore(path)
        self.user_store = (
            MemoryLineageStore(user_path)
            if user_path is not None
            and Path(user_path).resolve(strict=False)
            != Path(path).resolve(strict=False)
            else None
        )

    def on_event(self, event: AgentEvent) -> None:
        context = current_execution_trace_context()
        trace_id = str(getattr(event, "trace_id", "") or context.trace_id)
        span_id = str(getattr(event, "span_id", "") or context.span_id)
        parent_span_id = str(
            getattr(event, "parent_span_id", "") or context.parent_span_id)
        turn_id = str(getattr(event, "turn_id", "") or context.turn_id)
        step = _int(getattr(event, "step", 0) or context.step)
        session_id = str(
            getattr(event, "session_id", "") or context.session_id)
        run_id = str(getattr(event, "run_id", "") or context.run_id)
        task_id = str(getattr(event, "task_id", "") or context.task_id)
        agent_id = str(getattr(event, "agent_id", "") or context.agent_id)
        shared = {
            "trace_id": trace_id or new_trace_seed(16),
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "turn_id": turn_id,
            "step": step,
            "session_id": session_id,
            "run_id": run_id,
            "task_id": task_id,
            "agent_id": agent_id,
        }
        if isinstance(event, MemoryCandidateObserved):
            self._append(
                action="candidate_observed",
                operation="candidate",
                subject_id=event.candidate_id,
                candidate_id=event.candidate_id,
                source=str(getattr(event, "source", "") or "auto-memory"),
                confidence=event.confidence,
                metadata={
                    "status": event.status,
                    "trigger": event.trigger,
                    "confidence": event.confidence,
                    "conflict_count": event.conflict_count,
                    "digest": event.digest,
                },
                **shared,
            )
            return
        if isinstance(event, MemoryWritten):
            operation = (
                "delete" if event.action in DELETE_ACTIONS else "write")
            self._append(
                action=event.action,
                operation=operation,
                subject_id=event.memory_id or event.candidate_id,
                memory_id=event.memory_id,
                candidate_id=event.candidate_id,
                scope=event.scope,
                kind=event.kind,
                source=event.source,
                confidence=getattr(event, "confidence", 0.0),
                ttl_seconds=getattr(event, "ttl_seconds", None),
                valid_to=getattr(event, "valid_to", ""),
                expires_at=getattr(event, "expires_at", None),
                memory_type=getattr(event, "memory_type", ""),
                origin=getattr(event, "origin", ""),
                stability_layer=getattr(event, "stability_layer", ""),
                sensitivity=getattr(event, "sensitivity", ""),
                related_ids=(event.previous_memory_id,),
                metadata={
                    "tokens": event.tokens,
                    "reason": event.reason,
                    "index_latency_ms": max(0.0, event.index_latency_ms),
                },
                **shared,
            )
            return
        if isinstance(event, MemoryGovernanceChanged):
            operation = (
                "delete" if event.action in DELETE_ACTIONS else "governance")
            self._append(
                action=event.action,
                operation=operation,
                subject_id=event.memory_id,
                memory_id=event.memory_id,
                scope=event.scope,
                kind=event.kind,
                revision=event.revision,
                source=str(
                    getattr(event, "source", "") or "memory-governance"),
                principal_id=event.operator,
                confidence=getattr(event, "confidence", 0.0),
                ttl_seconds=getattr(event, "ttl_seconds", None),
                valid_to=getattr(event, "valid_to", ""),
                expires_at=getattr(event, "expires_at", None),
                memory_type=getattr(event, "memory_type", ""),
                origin=getattr(event, "origin", ""),
                stability_layer=getattr(event, "stability_layer", ""),
                sensitivity=getattr(event, "sensitivity", ""),
                related_ids=event.affected_ids,
                metadata={
                    "previous_revision": event.previous_revision,
                    "tombstone_ids": list(event.tombstone_ids),
                    "reason": event.reason,
                    "policy_version": event.policy_version,
                    "index_latency_ms": max(0.0, event.index_latency_ms),
                    "deletion_manifest": dict(
                        getattr(event, "deletion_manifest", {}) or {}),
                },
                **shared,
            )
            return
        if isinstance(event, MemoryLoaded):
            for memory_id in event.entry_ids:
                self._append(
                    action="recalled",
                    operation="read",
                    subject_id=memory_id,
                    memory_id=memory_id,
                    source=event.source,
                    read_kind=str(
                        getattr(event, "read_kind", "") or "context_index"),
                    query_digest=str(getattr(event, "query_digest", "") or ""),
                    query_chars=_int(getattr(event, "query_chars", 0)),
                    result_count=_int(
                        getattr(event, "result_count", 0)
                        or len(event.entry_ids)),
                    principal_id=event.principal_id,
                    request_hash=event.request_hash,
                    metadata={"tokens": event.tokens, "status": event.status},
                    **shared,
                )

    def record_read(
        self,
        *,
        read_kind: str,
        entry_ids: Sequence[str] = (),
        query: str = "",
        query_chars: int = 0,
        tokens: int = 0,
        status: str = "ok",
        source: str = "memory",
        principal_id: str = "",
        context: ExecutionTraceContext | None = None,
        metadata: Mapping[str, object] | None = None,
        scope: str = "",
    ) -> MemoryLineageEvent:
        ctx = context or current_execution_trace_context()
        query_text = str(query or "")
        ids = tuple(dict.fromkeys(
            str(item) for item in entry_ids if str(item).strip()))
        return self._append(
            action="read",
            operation="read",
            subject_id=f"read-{uuid.uuid4().hex[:12]}",
            source=source or ctx.source or "memory",
            principal_id=principal_id or ctx.principal_id,
            read_kind=read_kind,
            query_digest=(
                hashlib.sha256(query_text.encode("utf-8")).hexdigest()
                if query_text else ""),
            query_chars=query_chars or len(query_text),
            result_count=len(ids),
            related_ids=ids,
            scope=scope,
            metadata={
                "tokens": max(0, int(tokens)),
                "status": str(status or "ok"),
                **dict(metadata or {}),
            },
            **_context_fields(ctx),
        )

    def record_entry_write(
        self,
        entry: object,
        *,
        action: str = "added",
        source: str = "",
        candidate_id: str = "",
        reason: str = "",
        context: ExecutionTraceContext | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> MemoryLineageEvent:
        fields = entry_operation_fields(entry)
        ctx = context or current_execution_trace_context()
        return self._append(
            action=action,
            operation="write",
            subject_id=str(getattr(entry, "id", "") or ""),
            memory_id=str(getattr(entry, "id", "") or ""),
            candidate_id=candidate_id,
            scope=str(getattr(entry, "scope_value", "") or ""),
            kind=str(getattr(entry, "kind_value", "") or ""),
            revision=_int(getattr(entry, "revision", 0)),
            source=source or str(getattr(entry, "source", "") or "manual"),
            principal_id=ctx.principal_id,
            related_ids=tuple(getattr(entry, "supersedes", ()) or ()),
            metadata={"reason": reason, **dict(metadata or {})},
            **fields,
            **_context_fields(ctx),
        )

    def record_entry_delete(
        self,
        entry: object,
        *,
        action: str = "deleted",
        reason: str = "",
        context: ExecutionTraceContext | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> MemoryLineageEvent:
        fields = entry_operation_fields(entry)
        ctx = context or current_execution_trace_context()
        return self._append(
            action=action,
            operation="delete",
            subject_id=str(getattr(entry, "id", "") or ""),
            memory_id=str(getattr(entry, "id", "") or ""),
            scope=str(getattr(entry, "scope_value", "") or ""),
            kind=str(getattr(entry, "kind_value", "") or ""),
            revision=_int(getattr(entry, "revision", 0)),
            source=ctx.source or "memory",
            principal_id=ctx.principal_id,
            metadata={"reason": reason, **dict(metadata or {})},
            **fields,
            **_context_fields(ctx),
        )

    def latency_summary(self) -> dict[str, object]:
        return self.store.latency_summary()

    def _append(self, **values: object) -> MemoryLineageEvent:
        action = cast(str, values.get("action") or "")
        subject_id = cast(str, values.get("subject_id") or "")
        if not action or not subject_id:
            raise ValueError("MemoryLineageEvent 缺少 action/subject_id")
        event = MemoryLineageEvent(
            event_id=f"memlin-{uuid.uuid4().hex[:16]}",
            at=datetime.now(timezone.utc).isoformat(),
            action=action,
            subject_id=subject_id,
            memory_id=cast(str, values.get("memory_id") or ""),
            candidate_id=cast(str, values.get("candidate_id") or ""),
            scope=cast(str, values.get("scope") or ""),
            kind=cast(str, values.get("kind") or ""),
            revision=_int(values.get("revision")),
            source=cast(str, values.get("source") or ""),
            principal_id=cast(str, values.get("principal_id") or ""),
            request_hash=cast(str, values.get("request_hash") or ""),
            related_ids=tuple(cast(
                Sequence[str], values.get("related_ids") or ())),
            metadata=cast(
                Mapping[str, object], values.get("metadata") or {}),
            operation=cast(str, values.get("operation") or ""),
            trace_id=cast(str, values.get("trace_id") or ""),
            span_id=cast(str, values.get("span_id") or ""),
            parent_span_id=cast(str, values.get("parent_span_id") or ""),
            turn_id=cast(str, values.get("turn_id") or ""),
            step=_int(values.get("step")),
            session_id=cast(str, values.get("session_id") or ""),
            run_id=cast(str, values.get("run_id") or ""),
            task_id=cast(str, values.get("task_id") or ""),
            agent_id=cast(str, values.get("agent_id") or ""),
            confidence=_optional_float(values.get("confidence")),
            ttl_seconds=_optional_float(values.get("ttl_seconds")),
            valid_to=cast(str, values.get("valid_to") or ""),
            expires_at=_optional_float(values.get("expires_at")),
            memory_type=cast(str, values.get("memory_type") or ""),
            origin=cast(str, values.get("origin") or ""),
            stability_layer=cast(str, values.get("stability_layer") or ""),
            sensitivity=cast(str, values.get("sensitivity") or ""),
            read_kind=cast(str, values.get("read_kind") or ""),
            query_digest=cast(str, values.get("query_digest") or ""),
            query_chars=_int(values.get("query_chars")),
            result_count=_int(values.get("result_count")),
        )
        saved = self.store.append(event)
        if self.user_store is not None and event.scope == "user":
            self.user_store.append(event)
        callback = getattr(self, "on_operation", None)
        if callable(callback):
            try:
                callback(event)
            except Exception:
                pass
        return saved
def _context_fields(context: ExecutionTraceContext) -> dict[str, object]:
    return {
        "trace_id": context.trace_id or new_trace_seed(16),
        "span_id": context.span_id,
        "parent_span_id": context.parent_span_id,
        "turn_id": context.turn_id,
        "step": context.step,
        "session_id": context.session_id,
        "run_id": context.run_id,
        "task_id": context.task_id,
        "agent_id": context.agent_id,
    }

def execution_context_from_loop(
    loop: object,
    *,
    source: str = "",
) -> ExecutionTraceContext:
    """Derive memory operation trace/step context from a live loop."""
    current = current_execution_trace_context()
    binder = getattr(loop, "_trace_binder", None)
    observability = getattr(loop, "observability_trace_context", None)
    trace_id = str(
        current.trace_id
        or getattr(binder, "trace_id", "")
        or getattr(observability, "trace_id", "")
        or new_trace_seed(16)
    )
    runtime_state = getattr(loop, "runtime_state", None)
    turn_state = getattr(runtime_state, "turn", None)
    loop_state = getattr(turn_state, "loop_state", None)
    tool_context = getattr(loop, "tool_context", None)
    runtime = (
        getattr(getattr(loop, "_turn_tool_context", None), "runtime", None)
        or getattr(tool_context, "runtime", None)
    )
    turn_id = str(
        current.turn_id
        or getattr(loop, "_current_turn_id", "")
        or getattr(turn_state, "current_turn_id", "")
    )
    step = _int(
        current.step
        or getattr(loop_state, "step", 0)
    )
    session_id = str(
        getattr(runtime, "session_id", "")
        or current.session_id
    )
    task_id = str(
        getattr(loop, "current_task_id", "")
        or getattr(turn_state, "current_task_id", "")
        or current.task_id
        or turn_id
    )
    principal = getattr(tool_context, "principal", None)
    principal_id = str(
        getattr(principal, "subject", "")
        or current.principal_id
    )
    return ExecutionTraceContext(
        trace_id=trace_id,
        span_id=current.span_id,
        parent_span_id=current.parent_span_id,
        turn_id=turn_id,
        step=step,
        session_id=session_id,
        run_id=current.run_id,
        task_id=task_id,
        agent_id=current.agent_id,
        principal_id=principal_id,
        source=source or current.source or "memory",
    )

def entry_operation_fields(entry: object | None) -> EntryOperationFields:
    """Extract content-free write metadata for events and ledger records."""
    if entry is None:
        return {
            "confidence": 0.0,
            "ttl_seconds": None,
            "valid_to": "",
            "expires_at": None,
            "memory_type": "",
            "origin": "",
            "stability_layer": "",
            "sensitivity": "",
        }
    metadata = getattr(entry, "metadata", {})
    metadata = metadata if isinstance(metadata, Mapping) else {}
    asset = getattr(entry, "asset", None)
    expires_at = _optional_float(
        getattr(asset, "expires_at", None)
        if asset is not None else metadata.get("expires_at")
    )
    valid_to = str(getattr(entry, "valid_to", "") or "")
    created_at = str(getattr(entry, "created_at", "") or "")
    ttl = _optional_float(metadata.get("ttl_seconds"))
    if ttl is None:
        deadline = (
            parse_memory_timestamp(valid_to)
            if valid_to else expires_at
        )
        created = parse_memory_timestamp(created_at) if created_at else None
        if deadline is not None:
            ttl = max(0.0, float(deadline) - float(created or deadline))
    return {
        "confidence": float(getattr(entry, "confidence", 0.0) or 0.0),
        "ttl_seconds": ttl,
        "valid_to": valid_to,
        "expires_at": expires_at,
        "memory_type": str(getattr(entry, "memory_type_value", "") or ""),
        "origin": str(getattr(entry, "origin_value", "")
                      if hasattr(entry, "origin_value")
                      else getattr(entry, "origin", "") or ""),
        "stability_layer": str(
            getattr(entry, "stability_layer_value", "")
            if hasattr(entry, "stability_layer_value")
            else getattr(entry, "stability_layer", "") or ""),
        "sensitivity": str(getattr(entry, "sensitivity_value", "") or ""),
    }

def _latency_percentiles(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {
            "p50": 0.0,
            "p95": 0.0,
            "p99": 0.0,
            "max": 0.0,
        }
    ordered = sorted(max(0.0, float(item)) for item in values)

    def percentile(percent: float) -> float:
        index = max(
            0,
            min(
                len(ordered) - 1,
                int(round((len(ordered) - 1) * percent)),
            ),
        )
        return round(ordered[index], 3)

    return {
        "p50": percentile(0.50),
        "p95": percentile(0.95),
        "p99": percentile(0.99),
        "max": round(ordered[-1], 3),
    }


__all__ = [
    "DELETE_ACTIONS",
    "LEDGER_SCHEMA_VERSION",
    "MAX_LINEAGE_FIELD_CHARS",
    "MAX_LINEAGE_RECORDS",
    "MemoryLineageEvent",
    "MemoryLineageRecorder",
    "MemoryLineageStore",
    "entry_operation_fields",
    "execution_context_from_loop",
]
