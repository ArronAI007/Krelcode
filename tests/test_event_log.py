"""Append-only event log sequence and hash-chain behavior."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.state.storage.event_log import EVENT_LOG_META_KEY, LocalEventLog


def test_event_log_sequence_and_hash_chain(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    log = LocalEventLog(path)

    first = log.append({"type": "start", "ts": 1.0})
    second = log.append({"type": "finish", "ts": 2.0})

    entries = log.read()
    assert first.sequence == 1
    assert second.sequence == 2
    assert entries[1].previous_hash == entries[0].digest
    assert entries[1].event_type == "finish"
    assert log.latest_sequence == 2


def test_event_log_recovers_after_malformed_tail(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text('{"type":"legacy","ts":1}\n{"broken"', encoding="utf-8")

    log = LocalEventLog(path)
    appended = log.append({"type": "new", "ts": 2.0})

    assert appended.sequence == 2
    assert [entry.event_type for entry in log.read()] == ["legacy", "new"]
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert json.loads(lines[-1])[EVENT_LOG_META_KEY]["sequence"] == 2


def test_event_log_ignores_corrupt_middle_lines(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text(
        '{"type":"one"}\nnot-json\n{"type":"two"}\n',
        encoding="utf-8",
    )

    entries = LocalEventLog(path).read()

    assert [entry.event_type for entry in entries] == ["one", "two"]
    assert entries[1].previous_hash == entries[0].digest


# -- 增量解析缓存 ------------------------------------------------------------------------------
#
# `read()` 曾经每次都重读并重解析整个 JSONL；一次 turn 里 `read_events` 会被调用多次
# （continuation 抓取、状态投影、UI 轮询），文件同时在增长 → O(n²)。现在只解析新增字节，
# 文件变短（截断/重写）才整体失效。

def test_read_parses_only_appended_bytes(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "events.jsonl"
    writer = LocalEventLog(path)
    for index in range(4):
        writer.append({"type": "event", "index": index})

    reader = LocalEventLog(path)           # 独立实例：缓存冷
    calls: list[str] = []
    original = reader._parse_text

    def counting(text: str, base: int):
        calls.append(text)
        return original(text, base)

    monkeypatch.setattr(reader, "_parse_text", counting)
    calls.clear()                          # 忽略构造期的扫描

    writer.append({"type": "event", "index": 4})
    assert len(reader.read()) == 5
    assert len(calls) == 1                 # 只有新增的那一条被解析

    calls.clear()
    assert len(reader.read()) == 5
    assert calls == []                     # 文件没变 → 完全不解析


def test_truncated_file_invalidates_the_cache(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    log = LocalEventLog(path)
    log.append({"type": "event", "index": 0})
    log.append({"type": "event", "index": 1})
    assert len(log.read()) == 2

    path.write_text(json.dumps({"type": "only"}) + "\n", encoding="utf-8")

    entries = log.read()
    assert len(entries) == 1
    assert entries[0].sequence == 1


def test_partial_trailing_line_is_left_for_the_next_read(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    log = LocalEventLog(path)
    log.append({"type": "event", "index": 0})
    log.read()

    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "event", "index": 1}))   # 没有换行
    assert len(log.read()) == 1                                    # 半行不算

    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    assert len(log.read()) == 2
