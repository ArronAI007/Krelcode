"""Memory health metrics (freshness/retrieval quality/consistency) and TTL."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from krelcode.core.settings import Settings
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.state.session.controller import SessionController
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.memory_time_utils import (
    MemoryTTLPolicy,
    memory_freshness,
)
from krelcode.state.session.memory_models import (
    MemoryEntry,
    MemoryScope,
    MemoryStabilityLayer,
    MemoryType,
)


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat()


def _write_entries(path: Path, entries: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in entries),
        encoding="utf-8",
    )


def _entry(
    entry_id: str,
    text: str,
    *,
    when: str,
    verified: str = "",
) -> dict[str, object]:
    return {
        "id": entry_id,
        "text": text,
        "created_at": when,
        "updated_at": when,
        "scope": "project",
        "kind": "knowledge",
        "memory_type": "project",
        "origin": "user_explicit",
        "stability_layer": "project_policy",
        "last_verified_at": verified,
        "review_state": "active",
        "lifecycle_status": "active",
        "confidence": 0.7,
        "why": "project fact",
        "how_to_apply": "use when relevant",
    }


def _store(tmp_path: Path, **kwargs) -> MemoryStore:
    return MemoryStore(
        tmp_path / "workspace",
        user_path=tmp_path / "home" / "entries.jsonl",
        **kwargs,
    )


def test_ttl_policy_and_freshness_calculation() -> None:
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    policy = MemoryTTLPolicy(ttl_seconds=10 * 86_400, downweight_factor=0.2)
    verified = MemoryEntry(
        id="verified",
        text="fact",
        created_at=_iso(now - timedelta(days=20)),
        updated_at=_iso(now - timedelta(days=20)),
        last_verified_at=_iso(now - timedelta(days=2)),
        scope=MemoryScope.PROJECT,
    )
    unverified = MemoryEntry(
        id="unverified",
        text="older fact",
        created_at=_iso(now - timedelta(days=20)),
        updated_at=_iso(now - timedelta(days=20)),
        scope=MemoryScope.PROJECT,
    )
    fresh = policy.freshness(
        verified, now=now.timestamp())
    stale = policy.freshness(
        unverified, now=now.timestamp())
    assert fresh.verified is True
    assert fresh.expired is False
    assert fresh.age_days == 2.0
    assert fresh.reference_kind == "last_verified_at"
    assert stale.verified is False
    assert stale.expired is True
    assert stale.reference_kind == "updated_at"
    assert stale.downweight_factor == 0.2
    assert memory_freshness(verified, now=now.timestamp(),
                            ttl_seconds=86_400).expired is True


def test_memory_health_report_tracks_freshness_quality_and_consistency(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, ttl_seconds=10 * 86_400,
                   ttl_downweight_factor=0.1)
    now = datetime.now(timezone.utc)
    _write_entries(store.project_path, [
        _entry("fresh", "project release verification uses pytest -q",
               when=_iso(now), verified=_iso(now)),
        _entry("expired", "project release verification uses pytest -q",
               when=_iso(now - timedelta(days=40))),
        _entry("flask", "project uses Flask", when=_iso(now), verified=_iso(now)),
        _entry("not-flask", "project does not use Flask",
               when=_iso(now), verified=_iso(now)),
    ])
    store.metadata_index.rebuild_from_files((store.project_path,))
    report = store.memory_health_report(now=now.timestamp())
    freshness = report.freshness
    assert freshness.entry_count == 4
    assert freshness.verified_count == 3
    assert freshness.never_verified_count == 1
    assert freshness.expired_count == 1
    assert freshness.age_seconds_p95 > 10 * 86_400
    expired_metric = next(
        item for item in freshness.entries if item.memory_id == "expired")
    assert expired_metric.freshness.expired is True
    assert expired_metric.freshness.downweight_factor == 0.1
    assert report.ttl_seconds == 10 * 86_400
    assert report.ttl_downweight_factor == 0.1

    # No search has run yet: retrieval quality exists but has zero samples.
    assert report.retrieval_quality.sample_count == 0
    hits = store.search_explained(
        "release verification pytest", limit=4, now=now.timestamp())
    assert hits and "fresh" in {hit.entry.id for hit in hits}
    by_id = {hit.entry.id: hit.score for hit in hits}
    assert by_id["fresh"].ttl_expired is False
    assert "expired" in by_id
    assert by_id["expired"].ttl_expired is True
    assert by_id["expired"].ttl_downweight == 0.1
    assert by_id["expired"].final_score < by_id["fresh"].final_score
    assert "ttl-expired:" in " ".join(by_id["expired"].reasons)

    after = store.memory_health_report(now=now.timestamp())
    assert after.retrieval_quality.sample_count == 1
    assert after.retrieval_quality.returned_count == len(hits)
    assert after.retrieval_quality.average_relevance > 0
    assert after.retrieval_quality.p95_relevance >= (
        after.retrieval_quality.p50_relevance)
    serialized = json.dumps(report.to_dict(), ensure_ascii=False)
    assert "release verification" not in serialized
    assert "project uses Flask" not in serialized

    consistency = report.consistency
    assert consistency.entry_count == 4
    assert consistency.conflict_pair_count >= 1
    assert consistency.conflicting_entry_count >= 2
    assert consistency.conflict_rate > 0
    pairs = {
        tuple(sorted((item.memory_id, item.other_id)))
        for item in consistency.conflicts
    }
    assert ("flask", "not-flask") in pairs


def test_ttl_expired_memory_is_downweighted_and_not_primary(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, ttl_seconds=86_400, ttl_downweight_factor=0.1)
    now = datetime.now(timezone.utc)
    _write_entries(store.project_path, [
        _entry("fresh", "release verification uses pytest", when=_iso(now),
               verified=_iso(now)),
        _entry("expired", "release verification uses pytest",
               when=_iso(now - timedelta(days=5))),
    ])
    store.metadata_index.rebuild_from_files((store.project_path,))
    content, selected = store.context_view()
    assert [entry.id for entry in selected] == ["fresh"]
    assert "fresh" in content
    _, indexed, _ = store.index_view()
    assert [entry.id for entry in indexed] == ["fresh"]

    # Explicit search still finds both, but the expired entry is secondary.
    hits = store.search_explained("release verification pytest", limit=5)
    by_id = {hit.entry.id: hit.score for hit in hits}
    assert by_id["expired"].ttl_expired is True
    assert by_id["expired"].ttl_downweight == 0.1
    assert by_id["expired"].final_score < by_id["fresh"].final_score

    # Successful verification refreshes freshness and returns it to primary.
    updated = store.record_use("expired", success=True)
    assert updated is not None and updated.last_verified_at
    content, selected = store.context_view()
    assert {entry.id for entry in selected} == {"fresh", "expired"}


def test_ttl_settings_and_health_commands(tmp_path: Path) -> None:
    defaults = Settings.from_config({})
    assert defaults.memory.ttl_days == 30.0
    assert defaults.memory.ttl_downweight_factor == 0.25
    configured = Settings.from_config({
        "memory": {"ttl_days": 2, "ttl_downweight_factor": 0.1},
    })
    assert configured.memory.ttl_days == 2.0
    assert configured.memory.ttl_downweight_factor == 0.1

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = MemoryStore(workspace, user_path=tmp_path / "home" / "entries.jsonl")
    now = datetime.now(timezone.utc)
    _write_entries(store.project_path, [
        _entry("fresh", "project uses Flask", when=_iso(now), verified=_iso(now)),
        _entry("old", "project does not use Flask",
               when=_iso(now - timedelta(days=60))),
    ])
    loop = AgentLoop(
        llm=MockProvider(scripted=[]),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=workspace),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    loop.memory_store = store
    controller = SessionController(loop, workspace_root=workspace)
    metrics = asyncio.run(controller.execute_command("/memory metrics"))
    metrics_output = "\n".join(metrics.output)
    assert "freshness ·" in metrics_output
    assert "retrieval_quality ·" in metrics_output
    assert "consistency ·" in metrics_output
    health = asyncio.run(controller.execute_command("/memory health"))
    health_output = "\n".join(health.output)
    assert "ttl ·" in health_output
    assert "expired_ids · old" in health_output
    assert "conflicts ·" in health_output
