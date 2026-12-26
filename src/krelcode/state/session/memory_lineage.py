"""Content-free, append-only lineage for memory governance."""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence, cast

from krelcode.core.events import AgentEvent
from krelcode.core.context_events import MemoryCandidateObserved, MemoryGovernanceChanged, MemoryLoaded, MemoryWritten

MAX_LINEAGE_FIELD_CHARS = 256
MAX_LINEAGE_RECORDS = 20_000


def _text(value: object, limit: int = MAX_LINEAGE_FIELD_CHARS) -> str:
    return " ".join(str(value or "").split())[:limit]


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

    def __post_init__(self) -> None:
        for name in (
            "event_id", "at", "action", "subject_id", "memory_id",
            "candidate_id", "scope", "kind", "source", "principal_id",
            "request_hash",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name), 512))
        object.__setattr__(self, "revision", max(0, int(self.revision or 0)))
        object.__setattr__(
            self,
            "related_ids",
            tuple(dict.fromkeys(
                item for raw in self.related_ids
                if (item := _text(raw))
            )),
        )
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "at": self.at,
            "action": self.action,
            "subject_id": self.subject_id,
            "memory_id": self.memory_id,
            "candidate_id": self.candidate_id,
            "scope": self.scope,
            "kind": self.kind,
            "revision": self.revision,
            "source": self.source,
            "principal_id": self.principal_id,
            "request_hash": self.request_hash,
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
            revision=int(str(raw.get("revision") or 0)),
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
        )


class MemoryLineageStore:
    """Persist bounded lifecycle records without memory body text."""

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
        with self._lock:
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
    """Project AgentEvents into content-free memory lineage."""

    def __init__(self, path: Path) -> None:
        self.store = MemoryLineageStore(path)

    def on_event(self, event: AgentEvent) -> None:
        if isinstance(event, MemoryCandidateObserved):
            self._append(
                action="candidate_observed",
                subject_id=event.candidate_id,
                candidate_id=event.candidate_id,
                source="auto-memory",
                metadata={
                    "status": event.status,
                    "trigger": event.trigger,
                    "confidence": event.confidence,
                    "conflict_count": event.conflict_count,
                    "digest": event.digest,
                },
            )
            return
        if isinstance(event, MemoryWritten):
            self._append(
                action=event.action,
                subject_id=event.memory_id or event.candidate_id,
                memory_id=event.memory_id,
                candidate_id=event.candidate_id,
                scope=event.scope,
                kind=event.kind,
                source=event.source,
                related_ids=(event.previous_memory_id,),
                metadata={
                    "tokens": event.tokens,
                    "reason": event.reason,
                    "index_latency_ms": max(
                        0.0, event.index_latency_ms),
                },
            )
            return
        if isinstance(event, MemoryGovernanceChanged):
            self._append(
                action=event.action,
                subject_id=event.memory_id,
                memory_id=event.memory_id,
                scope=event.scope,
                kind=event.kind,
                revision=event.revision,
                source="memory-governance",
                principal_id=event.operator,
                related_ids=event.affected_ids,
                metadata={
                    "previous_revision": event.previous_revision,
                    "tombstone_ids": list(event.tombstone_ids),
                    "reason": event.reason,
                    "policy_version": event.policy_version,
                    "index_latency_ms": max(
                        0.0, event.index_latency_ms),
                },
            )
            return
        if isinstance(event, MemoryLoaded):
            for memory_id in event.entry_ids:
                self._append(
                    action="recalled",
                    subject_id=memory_id,
                    memory_id=memory_id,
                    source=event.source,
                    principal_id=event.principal_id,
                    request_hash=event.request_hash,
                    metadata={"tokens": event.tokens},
                )

    def latency_summary(self) -> dict[str, object]:
        return self.store.latency_summary()

    def _append(self, **values: object) -> None:
        action = cast(str, values.get("action") or "")
        subject_id = cast(str, values.get("subject_id") or "")
        if not action or not subject_id:
            return
        self.store.append(MemoryLineageEvent(
            event_id=f"memlin-{uuid.uuid4().hex[:16]}",
            at=datetime.now(timezone.utc).isoformat(),
            action=action,
            subject_id=subject_id,
            memory_id=cast(str, values.get("memory_id") or ""),
            candidate_id=cast(str, values.get("candidate_id") or ""),
            scope=cast(str, values.get("scope") or ""),
            kind=cast(str, values.get("kind") or ""),
            revision=int(str(values.get("revision") or 0)),
            source=cast(str, values.get("source") or ""),
            principal_id=cast(str, values.get("principal_id") or ""),
            request_hash=cast(str, values.get("request_hash") or ""),
            related_ids=tuple(cast(
                Sequence[str], values.get("related_ids") or ())),
            metadata=cast(
                Mapping[str, object], values.get("metadata") or {}),
        ))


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
    "MAX_LINEAGE_FIELD_CHARS",
    "MAX_LINEAGE_RECORDS",
    "MemoryLineageEvent",
    "MemoryLineageRecorder",
    "MemoryLineageStore",
]
