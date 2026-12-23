"""compact → context checkpoint 合并：旧目录只读兼容与 kind 过滤。"""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.agent.context.compact_summary import CompactSummary
from krelcode.agent.context.context_checkpoint_store import ContextCheckpointStore
from krelcode.core.codec import history_to_dicts
from krelcode.core.messages import Message


def _summary() -> CompactSummary:
    return CompactSummary.from_model_json_text(json.dumps({
        "goal": "migrated compact checkpoint",
        "completed": ["merge compact into context store"],
        "decisions": [],
        "files": [{"path": "src/a.py", "status": "modified", "note": "x"}],
        "tests": [{"name": "pytest", "status": "passed", "detail": "ok"}],
        "open_issues": [],
        "next_steps": ["run tests"],
        "critical_constraints": [],
    }))


def test_legacy_compact_directory_is_read_only_compatible(tmp_path: Path) -> None:
    summary = _summary()
    legacy_dir = tmp_path / ".krelcode" / "compact-checkpoints"
    legacy_dir.mkdir(parents=True)
    legacy_id = "000001-20250101-120000-abc123"
    payload = {
        "type": "compact_checkpoint",
        "version": 2,
        "id": legacy_id,
        "created_at": 100.0,
        "session_id": "s1",
        "turn_id": "t1",
        "trigger": "auto",
        "before_tokens": 100,
        "after_tokens": 20,
        "boundary": {"head_end": 1},
        "source_savings": {"total": 80},
        "rehydration": {"total_tokens": 12},
        "quality": {"fact_retention_rate": 0.95},
        "summary_full": summary.as_dict(),
        "file_hashes": [{"path": "src/a.py", "sha256": "ab" * 32, "size": 3}],
        "history": history_to_dicts([
            Message.system("SYS"), Message.user("old goal")]),
    }
    (legacy_dir / f"{legacy_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    store = ContextCheckpointStore(tmp_path)
    loaded = store.load(legacy_id)
    assert loaded is not None
    assert loaded.kind == "compact"
    assert loaded.summary.digest == summary.digest
    assert loaded.pre_compact_history == loaded.history
    assert len(loaded.pre_compact_history) == 2
    assert loaded.source_savings == {"total": 80}
    assert loaded.rehydration == {"total_tokens": 12}
    assert loaded.quality == {"fact_retention_rate": 0.95}
    assert loaded.boundary == {"head_end": 1}
    assert loaded.trigger == "auto"
    assert (loaded.before_tokens, loaded.after_tokens) == (100, 20)
    assert [item.path for item in loaded.file_hashes] == ["src/a.py"]

    assert store.latest_compact_before(
        session_id="s1", created_at=101.0).id == legacy_id
    matched = store.find_matching_compact_before(
        [Message.user(summary.render())],
        session_id="s1",
        created_at=101.0,
    )
    assert matched is not None and matched.id == legacy_id

    # compact 不参与 resume 的 context 查询；list 可按 kind 筛选
    assert store.latest_for_session("s1") is None
    assert [item["kind"] for item in store.list()] == ["compact"]
    assert store.list(kind="context") == []


def test_new_compact_writes_go_to_context_checkpoint_directory(
    tmp_path: Path,
) -> None:
    summary = _summary()
    store = ContextCheckpointStore(tmp_path)
    fresh = store.record_compact(
        pre_compact_history=[Message.system("SYS"), Message.user("before")],
        summary=summary,
        trigger="manual",
        before_tokens=50,
        after_tokens=10,
        session_id="s2",
        turn_id="t2",
    )
    assert fresh is not None
    assert fresh.kind == "compact"
    assert (tmp_path / ".krelcode" / "context-checkpoints" /
            f"{fresh.id}.json").is_file()
    assert not (tmp_path / ".krelcode" / "compact-checkpoints" /
                f"{fresh.id}.json").exists()
    assert store.load(fresh.id).summary.digest == summary.digest
