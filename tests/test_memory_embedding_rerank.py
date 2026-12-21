"""Remote embedding adapter, deterministic reranker and recall evaluation."""

from __future__ import annotations

from pathlib import Path

from krelcode.session.memory import MemoryStore
from krelcode.session.memory_models import (
    MemoryOrigin,
    MemoryScope,
    MemoryType,
)
from krelcode.session.memory_recall_eval import (
    MemoryRecallCase,
    MemoryRecallEvaluationSuite,
    evaluate_memory_recall,
    recommend_memory_retrieval,
)
from krelcode.session.memory_retrieval import (
    DeterministicMemoryReranker,
    LocalBm25MemoryAdapter,
    LocalEntityRelationMemoryAdapter,
    LocalHashingEmbeddingMemoryAdapter,
    MemoryRetrievalAdapters,
    RemoteEmbeddingMemoryAdapter,
)


class _FakeEmbedder:
    model_version = "fake-embed-v1"

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[list[str]] = []

    def embed_texts(self, texts):
        self.calls.append(list(texts))
        if self.fail:
            raise RuntimeError("embedding endpoint down")
        vectors = []
        for text in texts:
            lowered = str(text).casefold()
            vectors.append((
                1.0 if "pytest" in lowered else 0.0,
                1.0 if "release" in lowered else 0.0,
                1.0 if "database" in lowered else 0.0,
            ))
        return tuple(vectors)


def test_remote_embedding_adapter_caches_entries_and_degrades(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path, user_path=tmp_path / "user.jsonl")
    first = store.add("project release gate uses pytest")
    second = store.add("database migration rollback procedure")
    embedder = _FakeEmbedder()
    adapter = RemoteEmbeddingMemoryAdapter(embedder)
    entries = (first, second)
    scores = adapter.score("pytest release", entries)
    assert scores[first.id] > scores.get(second.id, 0.0)
    first_call_count = len(embedder.calls)
    assert first_call_count == 2  # entries batch + query
    repeated = adapter.score("pytest release", entries)
    assert repeated[first.id] == scores[first.id]
    assert len(embedder.calls) == first_call_count + 1  # only query re-embedded

    broken = RemoteEmbeddingMemoryAdapter(_FakeEmbedder(fail=True))
    assert broken.score("pytest release", entries) == {}


def test_deterministic_reranker_boosts_verified_user_memory(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path, user_path=tmp_path / "user.jsonl")
    trusted = store.add(
        "release verification uses pytest",
        scope=MemoryScope.USER,
        memory_type=MemoryType.USER,
        origin=MemoryOrigin.USER_EXPLICIT,
    )
    inferred = store.add(
        "release verification uses pytest",
        scope=MemoryScope.PROJECT,
        memory_type=MemoryType.PROJECT,
        origin=MemoryOrigin.AGENT_INFERRED,
        why="inferred pattern",
        how_to_apply="run checks",
    )
    hits = store.search_explained("release verification pytest", limit=5)
    assert hits[0].entry.id == trusted.id
    by_id = {hit.entry.id: hit.score for hit in hits}
    assert by_id[trusted.id].rerank_score > by_id[inferred.id].rerank_score
    assert "rerank" in by_id[trusted.id].reasons
    assert by_id[trusted.id].to_dict()["rerank_score"] > 0
    manual = DeterministicMemoryReranker().rerank(
        "release verification", [trusted, inferred],
        {trusted.id: by_id[trusted.id], inferred.id: by_id[inferred.id]},
    )
    assert manual[trusted.id] > manual[inferred.id]


def test_recall_eval_with_hybrid_adapters_and_reranker(tmp_path: Path) -> None:
    adapters = MemoryRetrievalAdapters(
        bm25=LocalBm25MemoryAdapter(),
        vector=LocalHashingEmbeddingMemoryAdapter(),
        relation=LocalEntityRelationMemoryAdapter(),
        reranker=DeterministicMemoryReranker(),
    )
    store = MemoryStore(
        tmp_path,
        user_path=tmp_path / "user.jsonl",
        retrieval_adapters=adapters,
    )
    tests = store.add(
        "project test command is pytest -q",
        topic="tests", memory_type="project",
        why="verification gate", how_to_apply="run before release",
    )
    unrelated = store.add(
        "database migration uses alembic",
        topic="database", memory_type="project",
        why="schema changes", how_to_apply="run alembic upgrade",
    )
    report = evaluate_memory_recall(
        store,
        MemoryRecallEvaluationSuite(cases=(
            MemoryRecallCase(
                case_id="test-command",
                query="pytest test command release",
                expected_ids=(tests.id,),
                forbidden_ids=(unrelated.id,),
                limit=1,
            ),
        )),
    )
    assert report.recall == 1.0
    assert report.precision > 0
    assert report.contamination_rate == 0.0
    assert report.stale_hit_rate == 0.0
    assert report.p95_latency_ms >= report.p50_latency_ms
    recommendation = recommend_memory_retrieval(report)
    assert recommendation.reason == "current_hybrid_recall_sufficient"
