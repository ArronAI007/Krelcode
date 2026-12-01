"""Durable memory deletion, retention and reversible AutoDream tests."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from krelcode.contracts.state_objects import StateObjectStatus
from krelcode.session.memory import (
    MemoryLifecyclePolicy,
    MemoryLifecycleReaper,
    MemoryStore,
    MemoryTombstoneBlocked,
)
from krelcode.session.memory_dream import (
    DreamKind,
    MemoryDreamCoordinator,
    MemoryDreamStore,
)


def _store(root: Path) -> MemoryStore:
    return MemoryStore(root, user_path=root / "home" / "entries.jsonl")


def test_tombstone_survives_restart_and_blocks_migration_reintroduction(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    entry = store.add("项目测试命令是 pytest", source_event_id="turn-1")
    raw = json.loads(store.path.read_text(encoding="utf-8").splitlines()[0])

    store.remove(entry.id)
    assert store.list(limit=0) == ()
    assert store.tombstone_registry.records()[0].memory_id == entry.id

    reopened = _store(tmp_path)
    with pytest.raises(MemoryTombstoneBlocked):
        reopened.add("项目测试命令是 pytest", source_event_id="turn-1")

    # Simulate an importer that preserves text but assigns a new surrogate id.
    raw["id"] = "imported-project-memory"
    reopened.path.write_text(
        json.dumps(raw, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    reopened.migrate()
    reopened.metadata_index.rebuild_from_files(
        (reopened.path,),
        tombstone_registry=reopened.tombstone_registry,
    )

    assert reopened.list(limit=0) == ()
    assert reopened.metadata_index.list(limit=0) == ()


def test_user_tombstone_applies_across_workspaces(tmp_path: Path) -> None:
    user_path = tmp_path / "home" / "memory.jsonl"
    first = MemoryStore(tmp_path / "project-a", user_path=user_path)
    second = MemoryStore(tmp_path / "project-b", user_path=user_path)
    entry = first.add(
        "用户偏好使用中文",
        scope="user",
        source_event_id="preference-1",
    )

    first.remove(entry.id)

    with pytest.raises(MemoryTombstoneBlocked):
        second.add(
            "用户偏好使用中文",
            scope="user",
            source_event_id="preference-1",
        )


def test_reaper_respects_stability_layer_retention(tmp_path: Path) -> None:
    store = _store(tmp_path)
    old = (
        datetime.now(timezone.utc) - timedelta(days=120)
    ).isoformat()
    profile = store.add(
        "用户偏好简洁回答",
        scope="user",
        stability_layer="profile",
        origin="user_explicit",
    )
    policy = store.add(
        "项目发布前必须运行 pytest",
        scope="project",
        stability_layer="project_policy",
        why="发布门禁",
        how_to_apply="运行 pytest",
        memory_type="project",
    )
    event = store.add(
        "本轮优先使用快速模式",
        scope="session",
        stability_layer="event_preference",
        origin="user_explicit",
    )
    for entry in (profile, policy, event):
        store._replace_entry(replace(
            entry,
            created_at=old,
            updated_at=old,
        ))

    result = MemoryLifecycleReaper(store).reap()
    by_id = {
        entry.id: entry
        for entry in store.list(limit=0, include_inactive=True)
    }

    assert result.errors == ()
    assert by_id[profile.id].lifecycle_status is StateObjectStatus.ACTIVE
    assert by_id[policy.id].lifecycle_status is StateObjectStatus.ACTIVE
    assert by_id[event.id].lifecycle_status is StateObjectStatus.ARCHIVED


def test_reaper_does_not_hard_delete_without_confirmation(tmp_path: Path) -> None:
    store = _store(tmp_path)
    entry = store.add("一次性偏好", scope="session")

    result = MemoryLifecycleReaper(
        store,
        policy=MemoryLifecyclePolicy(
            event_preference_decay_after_seconds=0,
            event_preference_archive_after_seconds=0,
            event_preference_delete_after_seconds=0,
        ),
    ).reap(allow_hard_delete=True)

    assert result.deleted == ()
    assert result.errors
    assert store.list(limit=0, include_inactive=True)[0].id == entry.id


def test_reaper_hard_delete_writes_tombstone_after_confirmation(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    entry = store.add("过期一次性偏好", scope="session")

    result = MemoryLifecycleReaper(
        store,
        policy=MemoryLifecyclePolicy(
            event_preference_decay_after_seconds=0,
            event_preference_archive_after_seconds=0,
            event_preference_delete_after_seconds=0,
        ),
    ).reap(
        allow_hard_delete=True,
        confirm_hard_delete=True,
    )

    assert result.deleted == (entry.id,)
    assert store.list(limit=0, include_inactive=True) == ()
    assert store.tombstone_registry.records()[0].memory_id == entry.id


def test_dream_merge_is_reversible_and_requires_hard_delete_confirmation(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    first = store.add("项目使用 pytest", source_event_id="turn-1")
    second = store.add("项目使用 pytest", source_event_id="turn-2")
    coordinator = MemoryDreamCoordinator(store, MemoryDreamStore(tmp_path))
    proposal = next(
        item for item in coordinator.run()
        if item.kind is DreamKind.MERGE_DUPLICATES
    )

    with pytest.raises(ValueError, match="Hard Delete"):
        coordinator.accept(proposal.id, hard_delete=True)

    accepted = coordinator.accept(proposal.id)
    assert accepted is not None
    active = store.list(limit=0, scopes=("project",))
    assert len(active) == 1
    assert set(active[0].supersedes) == {first.id, second.id}
    history = {
        entry.id: entry
        for entry in store.list(
            limit=0,
            scopes=("project",),
            include_inactive=True,
        )
    }
    assert history[first.id].lifecycle_status is StateObjectStatus.SUPERSEDED
    assert history[second.id].lifecycle_status is StateObjectStatus.SUPERSEDED

    store.migrate()
    rebuilt_active = store.list(limit=0, scopes=("project",))
    assert [entry.id for entry in rebuilt_active] == [active[0].id]
