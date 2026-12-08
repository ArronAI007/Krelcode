"""崩溃点一致性：entry 已写、快照未写（Wave C / US2，关闭 FLOW-002）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

import pytest

from krelcode.core.codec import history_to_dicts
from krelcode.core.messages import Message
from krelcode.core.session_entries import EntryKind, SessionEntry
from krelcode.session.entry_store import (
    append_entry,
    iter_entries,
    load_history_projection,
    migrate_history_to_entries,
)


def _entry(entry_id: str, parent: str, text: str) -> SessionEntry:
    return SessionEntry(
        entry_id=entry_id,
        parent_id=parent,
        kind=EntryKind.MESSAGE,
        role="user",
        message={"role": "user", "content": text},
    )


def _write_snapshot(path: Path, messages: List[Message]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "history",
            "ts": 1.0,
            "messages": history_to_dicts(messages),
        }, ensure_ascii=False) + "\n")


def test_entry_written_snapshot_missing(tmp_path: Path) -> None:
    """FLOW-002：条目已写、快照未写 → 历史仍包含该条目。"""
    path = tmp_path / "session.jsonl"
    _write_snapshot(path, [Message.user("上一轮")])
    append_entry(path, _entry("s:1", "", "上一轮"))
    append_entry(path, _entry("s:2", "s:1", "崩溃前这一句"))

    history, stats = load_history_projection(path)

    assert [m.content for m in history] == ["上一轮", "崩溃前这一句"]
    assert stats.get("entries") == 2


def test_partial_tail_is_skipped_visibly(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    append_entry(path, _entry("s:1", "", "完整"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"type": "entry", "entry_id": "s:2", "kind": "mess\n')

    history, stats = load_history_projection(path)

    assert [m.content for m in history] == ["完整"]
    assert stats["skipped"] == 1, "残行必须被计数（可见），不能静默"


def test_legacy_snapshot_only_session_loads(tmp_path: Path) -> None:
    """旧格式（仅快照）可读；迁移只发生在新分支文件，源会话保持只读。"""
    source = tmp_path / "legacy.jsonl"
    _write_snapshot(source, [Message.user("一"), Message.assistant("二")])
    before = source.read_bytes()

    assert list(iter_entries(source)) == []
    history, _stats = load_history_projection(source)
    assert history == (), "没有 entry 时由调用方回退到快照"

    # 迁移写入新分支文件（不是源文件）
    branch = tmp_path / "branch.jsonl"
    appended = migrate_history_to_entries(
        branch, [Message.user("一"), Message.assistant("二")])
    assert appended == 2
    assert source.read_bytes() == before, "resume 之后源会话必须逐字节不变"
    projected, stats = load_history_projection(branch)
    assert [m.content for m in projected] == ["一", "二"]
    assert stats.get("entries") == 2


def test_migration_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "legacy.jsonl"
    _write_snapshot(path, [Message.user("一")])
    assert migrate_history_to_entries(path, [Message.user("一")]) == 1
    assert migrate_history_to_entries(path, [Message.user("一")]) == 0
    assert len(list(iter_entries(path))) == 1


def test_projected_history_is_repaired_before_provider(tmp_path: Path) -> None:
    """T033/FR-009：投影里的悬挂 tool_calls 必须在交给 provider 前修掉。"""
    from krelcode.core.messages import ToolCall, repair_history, unpaired_tool_calls

    path = tmp_path / "session.jsonl"
    append_entry(path, _entry("s:1", "", "看图"))
    append_entry(path, SessionEntry(
        entry_id="s:2", parent_id="s:1", kind=EntryKind.MESSAGE, role="assistant",
        message={"role": "assistant", "content": "",
                 "tool_calls": [{"id": "c1", "name": "read_file", "arguments": {}}]},
    ))

    projected, _stats = load_history_projection(path)
    assert unpaired_tool_calls(list(projected)) == 1, "投影本身保留原始事实"

    history = list(projected)
    report = repair_history(history)
    assert unpaired_tool_calls(history) == 0, "修复后协议必须合法"
    assert report.repaired is True
    assert report.detail, "修复必须给出可见说明"


def test_load_time_repair_is_recorded_in_branch(tmp_path: Path) -> None:
    """T034/FR-003：载入期修复要在**新分支**文件里留 repair 条目（源文件只读）。"""
    from krelcode.session.recorder import SessionRecorder

    source = tmp_path / "source.jsonl"
    _write_snapshot(source, [Message.user("一")])
    append_entry(source, _entry("s:1", "", "一"))
    before = source.read_bytes()

    # 新分支：recorder 补写 repair 条目
    branch = tmp_path / "branch.jsonl"
    from krelcode.core.events import EventBus

    recorder = SessionRecorder(branch, lambda: [Message.user("一")])
    recorder.attach(EventBus())
    recorder.record_repair(dropped_count=2, reason="repaired while loading")
    recorder.flush_history()

    kinds = [
        json.loads(line)["kind"]
        for line in branch.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("type") == "entry"
    ]
    assert "repair" in kinds, "新分支必须留下 repair 事实"
    assert source.read_bytes() == before, "源会话不得被修改"
