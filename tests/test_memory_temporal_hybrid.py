"""Temporal validity, entity linking, hashing embeddings and RRF fusion."""

from __future__ import annotations

from pathlib import Path

from krelcode.session.memory import MemoryStore
from krelcode.session.memory_models import (
    MemoryEntry,
    MemoryScope,
    MemoryType,
)
from krelcode.session.memory_retrieval import (
    LocalEntityRelationMemoryAdapter,
    LocalHashingEmbeddingMemoryAdapter,
    reciprocal_rank_fusion,
    score_memory_entry,
)


def _store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")


def test_memory_temporal_validity_and_as_of_recall(tmp_path: Path) -> None:
    store = _store(tmp_path)
    entry = store.add(
        "deploy command uses make release",
        valid_from="2020-01-01T00:00:00+00:00",
        valid_to="2020-02-01T00:00:00+00:00",
    )
    current = _store(tmp_path)
    assert all(item.id != entry.id for item in current.search("deploy command"))
    historical = current.search_explained(
        "deploy command", as_of="2020-01-15T00:00:00+00:00")
    assert [hit.entry.id for hit in historical] == [entry.id]
    future = current.search(
        "deploy command", as_of="2019-01-01T00:00:00+00:00")
    assert all(item.id != entry.id for item in future)


def test_invalidate_closes_validity_without_deleting(tmp_path: Path) -> None:
    store = _store(tmp_path)
    entry = store.add("release gate uses signed wheels")
    invalidated = store.invalidate(
        entry.id,
        at="2026-03-01T00:00:00+00:00",
        reason="replaced by new release pipeline",
    )
    assert invalidated is not None
    assert invalidated.valid_to == "2026-03-01T00:00:00+00:00"
    assert invalidated.revision > entry.revision
    assert all(item.id != entry.id for item in store.search("release gate"))
    reloaded = _store(tmp_path)
    as_of = reloaded.search_explained(
        "release gate", as_of="2026-02-01T00:00:00+00:00")
    assert [hit.entry.id for hit in as_of] == [entry.id]
    assert as_of[0].entry.valid_to == "2026-03-01T00:00:00+00:00"


def test_entity_linking_uses_code_entity_anchors() -> None:
    entry = MemoryEntry(
        id="mem-entity",
        text="release notes are generated from tags",
        created_at="2026-01-01T00:00:00+00:00",
        scope=MemoryScope.PROJECT,
        memory_type=MemoryType.PROJECT,
        metadata={"code_entities": [{
            "entity_id": "module:src/app.py",
            "entity_type": "module",
        }]},
    )
    adapter = LocalEntityRelationMemoryAdapter()
    assert adapter.score("src app deployment", (entry,))[entry.id] > 0
    assert adapter.score("unrelated billing", (entry,)) == {}


def test_hashing_embedding_adapter_is_deterministic_and_semanticish() -> None:
    adapter = LocalHashingEmbeddingMemoryAdapter()
    related = MemoryEntry(
        id="related",
        text="deploy release artifacts with signed wheels",
        created_at="2026-01-01T00:00:00+00:00",
    )
    unrelated = MemoryEntry(
        id="unrelated",
        text="database migration rollback procedure",
        created_at="2026-01-01T00:00:00+00:00",
    )
    first = adapter.score("deploy release artifacts", (related, unrelated))
    second = adapter.score("deploy release artifacts", (related, unrelated))
    assert first == second
    assert first[related.id] > first.get(unrelated.id, 0.0)


def test_rrf_fusion_rewards_consistent_rankers() -> None:
    fused = reciprocal_rank_fusion((
        {"a": 0.9, "b": 0.5, "c": 0.2},
        {"a": 0.8, "c": 0.4, "b": 0.1},
    ))
    assert fused["a"] == 1.0
    assert fused["a"] > fused["c"]
    assert fused["a"] > fused["b"]


def test_score_breakdown_exposes_rrf_and_defaults_zero() -> None:
    entry = MemoryEntry(
        id="mem-score",
        text="pytest release verification",
        created_at="2026-01-01T00:00:00+00:00",
    )
    base = score_memory_entry(entry, query="pytest release")
    fused = score_memory_entry(
        entry, query="pytest release", bm25_score=0.8, rrf_score=1.0)
    assert base.rrf_score == 0.0
    assert fused.rrf_score == 1.0
    assert fused.final_score > base.final_score
    assert "rrf" in fused.reasons
    assert fused.to_dict()["rrf_score"] == 1.0
