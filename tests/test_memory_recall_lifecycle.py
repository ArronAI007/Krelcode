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
    MemoryOrigin,
    MemoryScope,
    MemoryStabilityLayer,
    MemoryType,
)
from krelcode.session.memory_recall_eval import (
    MemoryRecallCase,
    MemoryRecallEvaluationSuite,
    evaluate_memory_recall,
)
from krelcode.session.memory_retrieval import (
    LocalBm25MemoryAdapter,
    LocalEntityRelationMemoryAdapter,
    LocalTokenVectorMemoryAdapter,
    score_memory_entry,
)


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
