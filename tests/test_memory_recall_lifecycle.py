"""Memory origin, stability, hybrid recall and evaluation tests."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from krelcode.session.memory import MemoryStore
from krelcode.session.memory_dream import (
    DreamKind,
    MemoryDreamProposal,
)
from krelcode.session.memory_models import (
    MemoryBoundaryPolicy,
    MemoryBoundaryViolation,
    MemoryClass,
    MemoryEntry,
    MemoryOrigin,
    MemoryScope,
    MemoryStabilityLayer,
    MemoryType,
)
from krelcode.session.memory_recall_eval import (
    coding_agent_recall_suite,
    recommend_memory_retrieval,
    MemoryRecallCase,
    MemoryRecallEvaluationSuite,
    evaluate_memory_recall,
)
from krelcode.session.memory_candidate_models import (
    MemoryCandidate,
    MemoryCandidateDraft,
    MemoryConflictDecision,
    MemoryCandidateTrigger,
    MemoryEvidence,
)
from krelcode.session.memory_candidate_queue import (
    MemoryCandidateQueue,
    decide_memory_conflict,
)
from krelcode.session.memory_revalidation import (
    build_memory_validation_context,
    capture_memory_validation_context,
)
from krelcode.session.memory_retrieval import (
    LocalBm25MemoryAdapter,
    LocalEntityRelationMemoryAdapter,
    LocalTokenVectorMemoryAdapter,
    ProjectSemanticGraphMemoryAdapter,
    score_memory_entry,
)
from krelcode.contracts.state_objects import SemanticEntityType, SemanticRelationType
from krelcode.contracts.state_semantics import ProjectSemanticEntity, ProjectSemanticRelation
from krelcode.storage.project_semantics import LocalProjectSemanticGraph


def _store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(
        tmp_path,
        user_path=tmp_path / "user-memory.jsonl",
    )


def test_memory_origin_stability_and_persona_boundary(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    profile = store.add(
        "用户偏好简洁回答，并保留关键证据。",
        scope=MemoryScope.USER,
        memory_type=MemoryType.USER,
        origin=MemoryOrigin.USER_EXPLICIT,
        stability_layer=MemoryStabilityLayer.PROFILE,
        source="manual",
    )
    policy = store.add(
        "项目发布前必须运行 pytest。",
        scope=MemoryScope.PROJECT,
        memory_type=MemoryType.PROJECT,
        origin=MemoryOrigin.USER_EXPLICIT,
        stability_layer=MemoryStabilityLayer.PROJECT_POLICY,
        why="该命令是项目验证门禁",
        how_to_apply="发布前执行 pytest",
    )
    event = store.add(
        "本次任务优先使用快速模式。",
        scope=MemoryScope.SESSION,
        memory_type=MemoryType.FEEDBACK,
        origin=MemoryOrigin.USER_EXPLICIT,
        stability_layer=MemoryStabilityLayer.EVENT_PREFERENCE,
        why="只适用于当前任务",
        how_to_apply="本轮使用快速模式",
    )
    assert profile.origin is MemoryOrigin.USER_EXPLICIT
    assert profile.stability_layer is MemoryStabilityLayer.PROFILE
    assert policy.stability_layer is MemoryStabilityLayer.PROJECT_POLICY
    assert event.stability_layer is MemoryStabilityLayer.EVENT_PREFERENCE
    with pytest.raises(MemoryBoundaryViolation):
        MemoryBoundaryPolicy.validate(
            scope=MemoryScope.PROJECT,
            origin=MemoryOrigin.USER_EXPLICIT,
            stability_layer=MemoryStabilityLayer.PROFILE,
        )
    with pytest.raises(MemoryBoundaryViolation):
        store.add(
            "不应存储的人设规则",
            scope=MemoryScope.USER,
            memory_type=MemoryType.USER,
            metadata={"stability_layer": "persona"},
        )


def test_explainable_hybrid_search_filters_and_scoring(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    profile = store.add(
        "release verification prefers signed wheel artifacts",
        scope=MemoryScope.USER,
        memory_type=MemoryType.USER,
        origin=MemoryOrigin.USER_EXPLICIT,
        stability_layer=MemoryStabilityLayer.PROFILE,
    )
    policy = store.add(
        "release verification runs pytest and signed artifact checks",
        scope=MemoryScope.PROJECT,
        memory_type=MemoryType.PROJECT,
        origin=MemoryOrigin.AGENT_INFERRED,
        stability_layer=MemoryStabilityLayer.PROJECT_POLICY,
        why="release gate",
        how_to_apply="run checks",
    )
    event = store.add(
        "this release verification should skip artifacts once",
        scope=MemoryScope.SESSION,
        memory_type=MemoryType.FEEDBACK,
        origin=MemoryOrigin.USER_EXPLICIT,
        stability_layer=MemoryStabilityLayer.EVENT_PREFERENCE,
        why="one-off",
        how_to_apply="skip only this turn",
    )
    hits = store.search_explained(
        "release verification artifacts",
        limit=3,
    )
    assert hits
    assert {hit.entry.id for hit in hits} >= {profile.id, policy.id}
    assert any("bm25" in hit.score.reasons for hit in hits)
    assert all(hit.score.final_score > 0 for hit in hits)
    filtered = store.search(
        "release verification",
        stability_layers=(MemoryStabilityLayer.PROJECT_POLICY,),
        origins=(MemoryOrigin.AGENT_INFERRED,),
        limit=5,
    )
    assert [item.id for item in filtered] == [policy.id]
    assert event.id not in {item.id for item in filtered}


def test_stability_layers_use_different_time_decay() -> None:
    base = {
        "id": "memory-1",
        "text": "release policy",
        "created_at": "2025-01-01T00:00:00+00:00",
        "updated_at": "2025-01-01T00:00:00+00:00",
        "scope": MemoryScope.PROJECT,
        "memory_type": MemoryType.PROJECT,
        "origin": MemoryOrigin.USER_EXPLICIT,
        "memory_class": MemoryClass.SEMANTIC,
    }
    from krelcode.session.memory_models import MemoryEntry

    policy = MemoryEntry(
        **base,
        stability_layer=MemoryStabilityLayer.PROJECT_POLICY,
    )
    event = MemoryEntry(
        **{
            **base,
            "id": "memory-2",
            "scope": MemoryScope.SESSION,
            "memory_type": MemoryType.FEEDBACK,
            "stability_layer": MemoryStabilityLayer.EVENT_PREFERENCE,
        },
    )
    now = 1_750_000_000.0
    policy_score = score_memory_entry(
        policy, query="release policy", now=now)
    event_score = score_memory_entry(
        event, query="release policy", now=now)
    assert policy_score.decay_score > event_score.decay_score


def test_memory_sqlite_index_survives_restart_and_supports_eval(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    first = store.add(
        "project release command is pytest -q",
        scope=MemoryScope.PROJECT,
        memory_type=MemoryType.PROJECT,
        origin=MemoryOrigin.USER_EXPLICIT,
        stability_layer=MemoryStabilityLayer.PROJECT_POLICY,
        why="stable command",
        how_to_apply="run before release",
    )
    unrelated = store.add(
        "project uses asyncio",
        scope=MemoryScope.PROJECT,
        memory_type=MemoryType.PROJECT,
        why="architecture",
        how_to_apply="prefer asyncio",
    )
    assert (tmp_path / ".krelcode" / "memory" / "memory-index.sqlite3").is_file()
    reloaded = _store(tmp_path)
    assert reloaded.search("pytest release")[0].id == first.id
    report = evaluate_memory_recall(
        reloaded,
        MemoryRecallEvaluationSuite(cases=(
            MemoryRecallCase(
                case_id="release-command",
                query="pytest release",
                expected_ids=(first.id,),
                forbidden_ids=(unrelated.id,),
                limit=1,
            ),
        )),
    )
    assert report.recall == 1.0
    assert report.precision > 0
    assert report.contamination_rate == 0.0
    assert report.average_latency_ms >= 0
    assert report.p50_latency_ms >= 0
    assert report.p95_latency_ms >= report.p50_latency_ms
    assert report.p99_latency_ms >= report.p95_latency_ms
    assert report.max_latency_ms >= report.p99_latency_ms


def test_optional_retrieval_adapters_and_dream_boundary() -> None:
    from krelcode.session.memory_models import MemoryEntry

    entry = MemoryEntry(
        id="memory-adapter",
        text="pytest release verification",
        created_at="2026-01-01T00:00:00+00:00",
        scope=MemoryScope.PROJECT,
        memory_type=MemoryType.PROJECT,
        topic="release verification",
        tags=("release", "pytest"),
        origin=MemoryOrigin.USER_EXPLICIT,
        stability_layer=MemoryStabilityLayer.PROJECT_POLICY,
    )
    assert LocalBm25MemoryAdapter().score("pytest release", (entry,))[
        entry.id
    ] > 0
    assert LocalTokenVectorMemoryAdapter().score(
        "release verification", (entry,))[entry.id] > 0
    assert LocalEntityRelationMemoryAdapter().score(
        "release", (entry,))[entry.id] > 0
    proposal = MemoryDreamProposal(
        id="dream-boundary",
        kind=DreamKind.CONSOLIDATE_TOPIC,
        title="Promote project policy",
        rationale="repeated evidence",
        memory_ids=(entry.id,),
        proposed_text=entry.text,
    )
    candidate = proposal.promotion_candidate()
    assert candidate["stability_layer"] == "project_policy"
    assert candidate["requires_human_approval"] is True
    assert candidate["may_modify_persona"] is False
    assert candidate["may_modify_user_profile"] is False


def test_evidence_weighting_and_conflict_decisions(tmp_path: Path) -> None:
    queue = MemoryCandidateQueue(
        tmp_path,
        path=tmp_path / ".krelcode" / "memory" / "candidates.jsonl",
    )
    draft = MemoryCandidateDraft(
        text="project tests use pytest -q",
        trigger=MemoryCandidateTrigger.SUCCESSFUL_TEST_REUSE,
        confidence=0.7,
        topic="test_command",
        evidence=(MemoryEvidence(
            kind="successful_test_result",
            turn_id="test-1",
            session_id="session-1",
            command="pytest -q",
        ),),
    )
    first, _ = queue.merge(draft)
    second, _ = queue.merge(MemoryCandidateDraft(
        text=draft.text,
        trigger=draft.trigger,
        confidence=draft.confidence,
        topic=draft.topic,
        evidence=(MemoryEvidence(
            kind="successful_test_result",
            turn_id="test-2",
            session_id="session-2",
            command="pytest -q",
        ),),
    ))
    assert first is not None and second is not None
    assert second.independent_evidence_count == 2
    assert second.source_reliability_score == pytest.approx(0.9)
    assert second.confidence > first.confidence
    correction = MemoryCandidate(
        id="correction",
        text="project tests must use pytest -q",
        trigger=MemoryCandidateTrigger.USER_CORRECTION,
        confidence=0.85,
        digest="correction",
        project_id="project",
        created_at="2026-01-02T00:00:00+00:00",
        updated_at="2026-01-02T00:00:00+00:00",
        evidence=(MemoryEvidence(
            kind="user_correction",
            turn_id="correct-1",
        ),),
    )
    old = MemoryCandidate(
        id="old",
        text="project tests use cargo test",
        trigger=MemoryCandidateTrigger.ARCHITECTURE_PATTERN,
        confidence=0.75,
        digest="old",
        project_id="project",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        evidence=(MemoryEvidence(
            kind="architecture_confirmation",
            turn_id="old-1",
        ),),
    )
    decision, _reason = decide_memory_conflict(correction, old)
    assert decision is MemoryConflictDecision.SUPERSEDE


def test_semantic_merge_suggestions_never_write(tmp_path: Path) -> None:
    queue = MemoryCandidateQueue(
        tmp_path,
        path=tmp_path / ".krelcode" / "memory" / "candidates.jsonl",
    )
    queue.merge(MemoryCandidateDraft(
        text="project release verification uses pytest signed artifacts",
        trigger=MemoryCandidateTrigger.TASK_COMPLETION,
        confidence=0.7,
    ))
    before = queue.list(limit=0)
    queue.merge(MemoryCandidateDraft(
        text="project release verification uses pytest signed package artifacts",
        trigger=MemoryCandidateTrigger.TASK_COMPLETION,
        confidence=0.7,
    ))
    suggestions = queue.semantic_merge_suggestions(threshold=0.55)
    assert suggestions
    assert suggestions[0].requires_review is True
    assert len(queue.list(limit=0)) == 2
    assert len(before) == 1


def test_code_evidence_revalidation_marks_stale_memory(
    tmp_path: Path,
) -> None:
    source = tmp_path / "src" / "app.py"
    source.parent.mkdir(parents=True)
    source.write_text("def run():\n    return 1\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    store = _store(tmp_path)
    metadata = capture_memory_validation_context(
        tmp_path,
        text="entry lives in src/app.py and symbol src/app.py::run",
        symbols=("src/app.py::run",),
    )
    entry = store.add(
        "entry lives in src/app.py and symbol src/app.py::run",
        scope=MemoryScope.PROJECT,
        memory_type=MemoryType.PROJECT,
        why="source reference",
        how_to_apply="check current source",
        metadata=metadata,
    )
    source.write_text("def run():\n    return 2\n", encoding="utf-8")
    report = store.revalidate_entry(
        entry.id,
        context=build_memory_validation_context(tmp_path),
    )
    assert report is not None
    assert report.status.value == "stale"
    refreshed = next(item for item in store.list(limit=0) if item.id == entry.id)
    assert refreshed.review_state.value == "needs_review"
    assert refreshed.confidence < entry.confidence


def test_project_semantic_graph_relation_adapter_and_eval_recommendation(
    tmp_path: Path,
) -> None:
    graph = LocalProjectSemanticGraph(tmp_path / "graph.json")
    graph.upsert_entity(ProjectSemanticEntity(
        entity_id="api-payment",
        entity_type=SemanticEntityType.API,
        name="payment API",
        project_id="project-1",
    ))
    graph.upsert_entity(ProjectSemanticEntity(
        entity_id="test-payment",
        entity_type=SemanticEntityType.TEST,
        name="payment integration test",
        project_id="project-1",
    ))
    graph.upsert_relation(ProjectSemanticRelation(
        relation_id="rel-payment-test",
        relation_type=SemanticRelationType.VERIFIES,
        source_entity_id="test-payment",
        target_entity_id="api-payment",
    ))
    entry = MemoryEntry(
        id="memory-payment",
        text="payment integration test runs pytest",
        created_at="2026-01-01T00:00:00+00:00",
        scope=MemoryScope.PROJECT,
        memory_type=MemoryType.PROJECT,
        stability_layer=MemoryStabilityLayer.PROJECT_POLICY,
    )
    adapter = ProjectSemanticGraphMemoryAdapter(graph)
    assert adapter.score("payment API", (entry,))[entry.id] > 0
    suite = coding_agent_recall_suite({
        "payment_ownership": entry.id,
    })
    assert suite.version == "coding-agent-v1"
    assert suite.cases[0].query == "which module owns the payment API"
    recommendation = recommend_memory_retrieval(
        evaluate_memory_recall(_store(tmp_path), suite),
    )
    assert recommendation.enable_vector is True
