"""压缩只追加条目，不改写原文（Wave B / US1，见 quickstart.md §2）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from krelcode.core.messages import Message
from krelcode.core.session_entries import EntryKind, project_entries
from krelcode.state.session.entry_recorder import EntryRecorder
from krelcode.state.session.entry_store import iter_entries


class _Collector:
    def __init__(self) -> None:
        self.records: List[Dict[str, Any]] = []

    def write(self, record: Dict[str, Any]) -> None:
        self.records.append(dict(record))

    def messages(self, view: str = "raw"):
        from krelcode.core.session_entries import SessionEntry

        entries = [
            SessionEntry(
                entry_id=str(record["entry_id"]),
                parent_id=str(record.get("parent_entry_id", "")),
                kind=str(record.get("kind", "message")),
                role=str(record.get("role", "")),
                message=record.get("message"),
                payload=record.get("payload") or {},
            )
            for record in self.records
            if record.get("type") == "entry"
        ]
        return project_entries(entries, view=view)


def _recorder() -> tuple[EntryRecorder, _Collector]:
    collector = _Collector()
    recorder = EntryRecorder(Path("/tmp/session.jsonl"), collector.write,
                             lambda: "session-1")
    return recorder, collector


class _CompactionEvent:
    before_tokens = 100
    after_tokens = 40
    strategy = "structured"
    generation = 1
    checkpoint_id = "ctx-1"

    def __init__(self, summary: str = "摘要内容") -> None:
        self.summary = summary


def test_compaction_appends_not_rewrites() -> None:
    recorder, collector = _recorder()
    history = [Message.user("一"), Message.assistant("二"), Message.user("三")]
    recorder.record_new(history)

    compacted = [Message.user("[compacted summary]\n摘要内容"), history[-1]]
    recorder.record_compaction(_CompactionEvent(), compacted)

    kinds = [record["kind"] for record in collector.records]
    assert kinds.count("message") == 3, "原文条目一条不少"
    assert kinds.count("compaction") == 1


def test_raw_view_equals_pre_compaction() -> None:
    recorder, collector = _recorder()
    history = [Message.user("一"), Message.assistant("二"), Message.user("三")]
    recorder.record_new(history)
    before = [m.content for m in collector.messages("raw").messages]

    compacted = [Message.user("[compacted summary]\n摘要内容"), history[-1]]
    recorder.record_compaction(_CompactionEvent(), compacted)
    after = [m.content for m in collector.messages("raw").messages]

    assert after == before, "raw 视图必须与压缩前逐条相等"


def test_covered_entry_ids_are_recorded() -> None:
    recorder, collector = _recorder()
    history = [Message.user("一"), Message.assistant("二")]
    recorder.record_new(history)

    recorder.record_compaction(
        _CompactionEvent(), [Message.user("[compacted summary]\n摘要内容")])

    payload = next(
        record["payload"] for record in collector.records
        if record["kind"] == "compaction")
    covered = payload["covered_entry_ids"]
    assert covered, "必须记录被摘要替代的条目 id（不用 history_index）"
    assert all(str(entry_id) for entry_id in covered)
    assert all(isinstance(entry_id, str) for entry_id in covered)


def test_parent_chain_not_restarted_after_compaction() -> None:
    recorder, collector = _recorder()
    history = [Message.user("一")]
    recorder.record_new(history)
    recorder.record_compaction(
        _CompactionEvent(), [Message.user("[compacted summary]\n摘要内容")])

    recorder.record_new([Message.user("[compacted summary]\n摘要内容"), Message.user("二")])

    appended = collector.records[len(history):]
    parents = [
        record.get("parent_entry_id", "")
        for record in appended
        if record.get("kind") == "message"
    ]
    assert parents, "压缩后追加的新消息必须存在"
    assert parents[0], "压缩后新条目必须续接当前链头，不能从根重开"


def test_failed_compaction_writes_no_half_entry() -> None:
    recorder, collector = _recorder()
    recorder.record_new([Message.user("一")])
    before = len(collector.records)

    recorder.record_compaction(_CompactionEvent(summary=""), [Message.user("一")])

    assert len(collector.records) == before, "无摘要时不得落半条压缩条目"


def test_repair_appends_marker_and_keeps_raw() -> None:
    """FR-003：打断修复追加 repair 条目，raw 视图仍保留被丢弃内容。"""
    recorder, collector = _recorder()
    history = [Message.user("一"), Message.assistant("二")]
    recorder.record_new(history)

    recorder.record_repair(dropped_count=1, reason="interrupted")

    kinds = [record["kind"] for record in collector.records]
    assert "repair" in kinds, "修复必须追加 marker，而不是只 pop"
    raw = [m.content for m in collector.messages("raw").messages]
    assert raw == ["一", "二"], "raw 视图仍保留被丢弃内容"


def test_repair_marker_truncates_model_view_only() -> None:
    from krelcode.core.session_entries import EntryKind, SessionEntry, project_entries

    entries = [
        SessionEntry(entry_id="s:1", parent_id="", kind=EntryKind.MESSAGE,
                     role="user", message={"role": "user", "content": "m0"}),
        SessionEntry(entry_id="s:2", parent_id="s:1", kind=EntryKind.MESSAGE,
                     role="user", message={"role": "user", "content": "m1"}),
        SessionEntry(entry_id="s:3", parent_id="s:2", kind=EntryKind.REPAIR,
                     payload={"dropped_count": 1}),
    ]
    assert [m.content for m in project_entries(entries, "model").messages] == ["m0"]
    assert [m.content for m in project_entries(entries, "raw").messages] == ["m0", "m1"]


def test_rewind_does_not_duplicate_messages() -> None:
    """SC-003/FR-011：回退后继续写入不得重复记录同一消息。"""
    recorder, collector = _recorder()
    recorder.record_new([Message.user("一"), Message.assistant("二"), Message.user("三")])

    # 回退到"保留 2 条"（模拟 rewind）：先追加 marker，再把历史写回
    recorder.record_rewind_entry(keep_count=2)
    recorder.record_new([Message.user("一"), Message.assistant("二")])

    texts = [m.content for m in collector.messages("raw").messages]
    assert texts == ["一", "二", "三"], f"回退不得重复记录: {texts}"


def test_repeat_message_within_history_is_kept() -> None:
    """按 digest 消费计数：用户连说两次同样的话仍要记录两次。"""
    recorder, collector = _recorder()
    recorder.record_new([Message.user("继续"), Message.user("继续")])
    texts = [m.content for m in collector.messages("raw").messages]
    assert texts == ["继续", "继续"]
