"""Content-free memory lineage and lifecycle trace tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.core.events import EventBus
from krelcode.core.context_events import MemoryCandidateObserved, MemoryLoaded, MemoryWritten
from krelcode.session.memory_lineage import (
    MemoryLineageRecorder,
    MemoryLineageStore,
)


def test_candidate_write_and_recall_share_one_content_free_trace(
    tmp_path: Path,
) -> None:
    path = tmp_path / "memory" / "lineage.jsonl"
    recorder = MemoryLineageRecorder(path)
    bus = EventBus()
    bus.subscribe(recorder.on_event)

    async def record() -> None:
        await bus.emit(MemoryCandidateObserved(
            candidate_id="candidate-1",
            status="accepted",
            trigger="explicit_remember",
            confidence=0.9,
            digest="candidate-digest",
        ))
        await bus.emit(MemoryWritten(
            memory_id="memory-1",
            action="accepted",
            scope="project",
            kind="knowledge",
            source="auto-memory:review",
            candidate_id="candidate-1",
            index_latency_ms=12.5,
        ))
        await bus.emit(MemoryLoaded(
            entry_ids=("memory-1",),
            tokens=12,
            source="scoped_memory",
            request_hash="request-hash",
            principal_id="reviewer",
        ))

    asyncio.run(record())

    trace = MemoryLineageStore(path).trace("memory-1")

    assert [item.action for item in trace] == [
        "candidate_observed",
        "accepted",
        "recalled",
    ]
    assert trace[-1].request_hash == "request-hash"
    assert trace[-1].principal_id == "reviewer"
    assert recorder.store.latency_summary()["diagnostic_write_samples"] == 1
    write = recorder.store.latency_summary()["write_index_latency_ms"]
    assert isinstance(write, dict) and write["p95"] == 12.5
    persisted = path.read_text(encoding="utf-8")
    assert "memory body must stay private" not in persisted
    assert "candidate-digest" in persisted


def test_trace_can_locate_all_events_from_candidate_id(
    tmp_path: Path,
) -> None:
    path = tmp_path / "lineage.jsonl"
    recorder = MemoryLineageRecorder(path)

    recorder.on_event(MemoryCandidateObserved(
        candidate_id="candidate-2",
        status="pending",
    ))
    recorder.on_event(MemoryWritten(
        memory_id="memory-2",
        action="accepted",
        candidate_id="candidate-2",
        index_latency_ms=4.0,
    ))

    assert [item.action for item in recorder.store.trace("candidate-2")] == [
        "candidate_observed",
        "accepted",
    ]
