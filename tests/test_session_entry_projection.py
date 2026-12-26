"""entry 事实流与历史投影（Wave A，见 quickstart.md §1）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

import pytest

from krelcode.core.codec import message_to_dict
from krelcode.core.messages import Message
from krelcode.core.session_entries import (
    EntryKind,
    HistoryProjection,
    SessionEntry,
    project_entries,
)
from krelcode.state.session.entry_store import append_entry, iter_entries


def _message_entry(entry_id: str, parent: str, text: str) -> SessionEntry:
    return SessionEntry(
        entry_id=entry_id,
        parent_id=parent,
        kind=EntryKind.MESSAGE,
        role="user",
        message=message_to_dict(Message.user(text)),
    )


def _chain(n: int) -> List[SessionEntry]:
    entries: List[SessionEntry] = []
    parent = ""
    for index in range(n):
        entry = _message_entry(f"s:{index + 1}", parent, f"m{index}")
        entries.append(entry)
        parent = entry.entry_id
    return entries


def test_raw_view_keeps_all_messages() -> None:
    entries = _chain(3) + [
        SessionEntry(
            entry_id="s:4", parent_id="s:3", kind=EntryKind.COMPACTION,
            payload={"summary": "摘要", "covered_entry_ids": ["s:1", "s:2"]},
        )
    ]
    projection = project_entries(entries, view="raw")
    assert [m.content for m in projection.messages] == ["m0", "m1", "m2"]


def test_model_view_applies_compaction() -> None:
    entries = _chain(3) + [
        SessionEntry(
            entry_id="s:4", parent_id="s:3", kind=EntryKind.COMPACTION,
            payload={"summary": "摘要", "covered_entry_ids": ["s:1", "s:2"]},
        )
    ]
    projection = project_entries(entries, view="model")
    texts = [m.content for m in projection.messages]
    assert texts[0].startswith("[compacted summary]"), "摘要插在被覆盖段的位置"
    assert texts[1:] == ["m2"], "未被覆盖的消息保留"
    assert projection.covered_entry_ids == ("s:1", "s:2")


def test_projection_is_replayable() -> None:
    entries = _chain(4)
    first = project_entries(entries, view="model")
    second = project_entries(entries, view="model")
    assert first == second
    assert isinstance(first, HistoryProjection)


def test_duplicate_entry_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    entry = _message_entry("s:1", "", "hello")
    assert append_entry(path, entry) is True
    assert append_entry(path, entry, known_ids={"s:1"}) is False
    assert [item.entry_id for item in iter_entries(path)] == ["s:1"]


def test_broken_parent_is_visible(tmp_path: Path) -> None:
    """parent 指向不存在的条目：投影不崩溃，且保留孤立消息（可见而非静默丢弃）。"""
    entries = [
        _message_entry("s:1", "ghost", "孤立消息"),
        _message_entry("s:2", "s:1", "接着"),
    ]
    projection = project_entries(entries, view="model")
    # 链在 s:1 处断掉：祖先链只包含 s:2 -> s:1（s:1 的父不存在即停止）
    assert [m.content for m in projection.messages] == ["孤立消息", "接着"]
    assert project_entries(entries, view="raw").messages[-1].content == "接着"


def test_iter_entries_skips_partial_tail(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    append_entry(path, _message_entry("s:1", "", "ok"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"type": "entry", "entry_id": "s:2"\n')
    stats = {"skipped": 0, "read": 0}
    entries = list(iter_entries(path, stats=stats))
    assert [entry.entry_id for entry in entries] == ["s:1"]
    assert stats["skipped"] == 1


def test_broken_chain_is_reported_in_projection() -> None:
    """FR-010：链条断裂必须可见（不静默截断祖先链）。"""
    entries = [_message_entry("s:1", "ghost", "孤立"), _message_entry("s:2", "s:1", "接着")]
    projection = project_entries(entries, view="model")
    assert projection.broken_entry_ids == ("s:1",), "断链的条目必须被报出"


def test_loop_history_is_cache_not_truth() -> None:
    """C-3.1/C-3.3：缓存可以就地改，但必须同时追加条目（用投影证明）。"""
    entries = _chain(2)
    projection = project_entries(entries, view="model")
    assert [m.content for m in projection.messages] == ["m0", "m1"]
    # 缓存（list）与投影是两份东西：改缓存不影响事实流
    cache = [m for m in projection.messages]
    cache.pop()
    assert [m.content for m in project_entries(entries, view="model").messages] == [
        "m0", "m1"]


def test_model_view_excludes_system_but_raw_keeps_it() -> None:
    """system 由调用方按当前工作区注入：不进 model 投影（否则每次重排都新增一条）。"""
    entries = [
        SessionEntry(entry_id="s:0", parent_id="", kind=EntryKind.MESSAGE,
                     role="system", message={"role": "system", "content": "SYS"}),
        _message_entry("s:1", "s:0", "m0"),
    ]
    assert [m.content for m in project_entries(entries, "model").messages] == ["m0"]
    assert [m.content for m in project_entries(entries, "raw").messages] == ["SYS", "m0"]


def test_raw_view_also_reports_broken_chain() -> None:
    """T036：审计视图（raw）同样要知道"这条记录挂不上祖先链"。"""
    entries = [_message_entry("s:1", "ghost", "孤立")]
    assert project_entries(entries, view="raw").broken_entry_ids == ("s:1",)
