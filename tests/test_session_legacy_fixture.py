"""旧会话样本迁移（Wave D / T028, SC-004）。"""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.core.codec import history_to_dicts
from krelcode.core.messages import Message
from krelcode.state.session.entry_store import iter_entries, load_history_projection
from krelcode.state.session.recorder import SessionRecorder


def _legacy_file(tmp_path: Path) -> Path:
    path = tmp_path / "legacy.jsonl"
    history = [Message.system("SYS"), Message.user("一"), Message.assistant("二")]
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "history", "ts": 1.0, "messages": history_to_dicts(history),
        }, ensure_ascii=False) + "\n")
    return path


def test_first_write_adds_entries_next_to_snapshot(tmp_path: Path) -> None:
    path = _legacy_file(tmp_path)
    history = [Message.system("SYS"), Message.user("一"), Message.assistant("二")]

    recorder = SessionRecorder(path, lambda: history)
    recorder.flush_history()

    types = [
        json.loads(line)["type"]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert "entry" in types, "首次写入必须补 entry"
    assert "history" in types, "兼容快照仍在（旧工具可读）"
    # model 视图排除 system（由调用方按当前工作区注入）；raw 视图保留原文
    projected, stats = load_history_projection(path)
    assert [m.content for m in projected] == ["一", "二"]
    raw, _ = load_history_projection(path, view="raw")
    assert [m.content for m in raw] == ["SYS", "一", "二"]
    assert stats.get("entries") == 3
    assert len(list(iter_entries(path))) == 3


def test_second_write_is_incremental(tmp_path: Path) -> None:
    path = _legacy_file(tmp_path)
    history = [Message.system("SYS"), Message.user("一")]
    recorder = SessionRecorder(path, lambda: history)
    recorder.flush_history()
    before = len(list(iter_entries(path)))

    history.append(Message.assistant("三"))
    recorder.flush_history()

    after = list(iter_entries(path))
    assert len(after) == before + 1, "增量追加，不重复旧消息"
    assert after[-1].parent_id == after[-2].entry_id
