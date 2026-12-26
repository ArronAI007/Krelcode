"""Unified derived-view watermarks, read modes, outbox and metrics tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import cast

from krelcode.contracts.json import JsonObject
from krelcode.contracts.derived_view import (
    DerivedJobStatus,
    DerivedViewKind,
    DerivedViewStatus,
    DerivedViewWatermark,
    ReadConsistencyMode,
)
from krelcode.contracts.derived_view_derivation import evaluate_derived_read
from krelcode.contracts.knowledge_query import KnowledgeQuery
from krelcode.contracts.tool import ToolContext
from krelcode.state.knowledge import LocalKnowledgeBase
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.memory_tool import MemorySearchTool
from krelcode.state.storage.derived_view_runtime import LocalDerivedViewRuntimeStore
from krelcode.execution.tools.code_impact_tool import CodeImpactTool


def _watermark(
    *,
    generation: int = 2,
    status: DerivedViewStatus = DerivedViewStatus.READY,
) -> DerivedViewWatermark:
    return DerivedViewWatermark(
        view_id="knowledge:test",
        kind=DerivedViewKind.KNOWLEDGE_INDEX,
        status=status,
        generation=generation,
        previous_generation=max(0, generation - 1),
        source_watermark="source-v2",
        indexed_at=10.0,
    )


def test_read_consistency_modes_fail_closed_for_snapshot_and_stale_view() -> None:
    fresh = _watermark()
    assert evaluate_derived_read(
        fresh, mode=ReadConsistencyMode.DERIVED_OK).allowed
    missing = evaluate_derived_read(
        fresh,
        mode=ReadConsistencyMode.SNAPSHOT,
        required_generation=3,
    )
    assert not missing.allowed
    assert missing.reason == "required-generation-not-ready"
    stale = _watermark(status=DerivedViewStatus.DEGRADED)
    assert not evaluate_derived_read(
        stale, mode=ReadConsistencyMode.DERIVED_OK).allowed
    assert evaluate_derived_read(
        stale, mode=ReadConsistencyMode.LATEST_AVAILABLE).allowed


def test_persistent_outbox_recovers_retries_and_tracks_stale_hits(
    tmp_path: Path,
) -> None:
    store = LocalDerivedViewRuntimeStore(tmp_path / "runtime.sqlite3")
    first = store.enqueue(
        view_id="knowledge:test",
        kind=DerivedViewKind.KNOWLEDGE_INDEX,
        source_watermark="source-v1",
        idempotency_key="same-source",
    )
    duplicate = store.enqueue(
        view_id="knowledge:test",
        kind=DerivedViewKind.KNOWLEDGE_INDEX,
        source_watermark="source-v1",
        idempotency_key="same-source",
    )
    assert duplicate.job_id == first.job_id
    claimed = store.claim(limit=1)
    assert claimed[0].status is DerivedJobStatus.RUNNING
    failed = store.fail(
        claimed[0].job_id,
        "temporary failure",
        retry_delay_ms=0,
    )
    assert failed.status is DerivedJobStatus.PENDING
    reclaimed = store.claim(limit=1, job_id=failed.job_id)
    completed = store.complete(reclaimed[0].job_id)
    assert completed.status is DerivedJobStatus.SUCCEEDED

    decision = evaluate_derived_read(
        _watermark(status=DerivedViewStatus.DEGRADED),
        mode=ReadConsistencyMode.LATEST_AVAILABLE,
    )
    store.record_read(decision)
    metrics = store.metrics(view_id="knowledge:test")
    assert metrics.total_reads == 1
    assert metrics.stale_hits == 1
    assert metrics.stale_hit_rate == 1.0
    assert metrics.pending_jobs == 0
    assert metrics.propagation_p99_ms >= metrics.propagation_p50_ms

    leased = store.enqueue(
        view_id="knowledge:test",
        kind=DerivedViewKind.KNOWLEDGE_INDEX,
        source_watermark="source-v2",
        idempotency_key="lease-recovery",
    )
    first_claim = store.claim(limit=1, job_id=leased.job_id, lease_ms=1)
    recovered = store.claim(
        limit=1,
        job_id=leased.job_id,
        now=first_claim[0].started_at + 10,
    )
    assert recovered[0].attempts == 2
    dead = store.fail(
        recovered[0].job_id,
        "permanent failure",
        max_attempts=1,
    )
    assert dead.status is DerivedJobStatus.DEAD


def test_knowledge_uses_watermark_read_decision_and_freshness_envelope(
    tmp_path: Path,
) -> None:
    directory = tmp_path / ".krelcode" / "knowledge"
    directory.mkdir(parents=True)
    (directory / "runbook.md").write_text(
        "# Runbook\n\nUse pytest.",
        encoding="utf-8",
    )
    runtime = LocalDerivedViewRuntimeStore(tmp_path / "runtime.sqlite3")
    base = LocalKnowledgeBase(
        tmp_path,
        home=tmp_path / "home",
        view_runtime=runtime,
    )

    result = base.search(KnowledgeQuery(query="pytest"))

    assert result.read_decision is not None
    assert result.read_decision.allowed
    assert result.hits[0].freshness_envelope["authority_kind"] == "derived"
    assert result.hits[0].freshness_envelope["index_generation"] == (
        result.read_decision.watermark.generation)

    blocked = base.search(KnowledgeQuery(
        query="pytest",
        read_consistency=ReadConsistencyMode.SNAPSHOT,
        required_generation=999,
    ))
    assert not blocked.hits
    metrics = runtime.metrics(view_id=f"knowledge:{tmp_path.resolve()}")
    assert metrics.stale_hits >= 1


def test_memory_metadata_index_exposes_watermark_and_decision(
    tmp_path: Path,
) -> None:
    store = MemoryStore(
        tmp_path,
        user_path=tmp_path / "memory.jsonl",
    )
    entry = store.add(
        "Use pytest.",
        scope="project",
        memory_type="project",
        why="verification",
        how_to_apply="run tests",
    )

    watermark = store.metadata_index.watermark()
    decision = store.metadata_index.read_decision()

    assert entry.id
    assert watermark.generation >= 1
    assert watermark.status is DerivedViewStatus.READY
    assert decision.allowed

    blocked = asyncio.run(MemorySearchTool(store).execute(
        {
            "query": "pytest",
            "read_consistency": "snapshot",
            "required_generation": 999,
        },
        ToolContext(workspace_root=tmp_path),
    ))
    assert blocked.is_error is True
    read_decision = cast(JsonObject, blocked.data["read_decision"])
    assert read_decision["reason"] == "required-generation-not-ready"


def test_code_graph_read_mode_and_evidence_carry_freshness(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.py").write_text(
        "def entry():\n    return 1\n",
        encoding="utf-8",
    )
    runtime = LocalDerivedViewRuntimeStore(tmp_path / "runtime.sqlite3")
    tool = CodeImpactTool(view_runtime=runtime)

    result = asyncio.run(tool.execute(
        {
            "path": "app.py",
            "read_consistency": "derived_ok",
        },
        ToolContext(workspace_root=tmp_path),
    ))

    assert result.is_error is False
    read_decision = cast(JsonObject, result.data["read_decision"])
    assert read_decision["allowed"] is True
    evidence = result.data["evidence"]
    assert isinstance(evidence, list) and evidence
    first = cast(JsonObject, evidence[0])
    metadata = cast(JsonObject, first["metadata"])
    freshness = cast(JsonObject, metadata["freshness_envelope"])
    assert cast(str, freshness["view_id"]).startswith("code-graph:")
    metrics = runtime.metrics(view_id=f"code-graph:{tmp_path.resolve()}")
    assert metrics.total_reads == 1
    assert metrics.pending_jobs == 0
