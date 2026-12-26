"""entry 读取是流式的（Wave D / SC-005）。"""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.core.session_entries import SessionEntry
from krelcode.state.session.entry_store import append_entry, iter_entries


def _write_many(path: Path, count: int) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for index in range(count):
            handle.write(json.dumps({
                "type": "entry",
                "entry_id": f"s:{index}",
                "parent_entry_id": f"s:{index - 1}" if index else "",
                "kind": "message",
                "role": "user",
                "message": {"role": "user", "content": f"m{index}"},
                "payload": {},
            }, ensure_ascii=False) + "\n")


def test_iter_entries_streams(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    _write_many(path, 3)
    stream = iter_entries(path)
    assert not isinstance(stream, list), "必须是生成器，不能先全量加载"
    first = next(stream)
    assert isinstance(first, SessionEntry)
    assert first.entry_id == "s:0"
    assert [entry.entry_id for entry in stream] == ["s:1", "s:2"]


def test_peak_memory_is_bounded(tmp_path: Path) -> None:
    """10 万条会话：逐条消费时的峰值不应随总条数线性增长。

    代理指标：消费过程中"同时持有"的对象数保持 O(1)——用 tracemalloc 的峰值
    对比"整文件读成 list"的基线。
    """
    import tracemalloc

    path = tmp_path / "big.jsonl"
    _write_many(path, 20_000)

    tracemalloc.start()
    peak_list = 0
    for _ in range(3):
        tracemalloc.reset_peak()
        lines = [line for line in path.open(encoding="utf-8")]
        peak_list = max(peak_list, tracemalloc.get_traced_memory()[1])
        del lines
    tracemalloc.stop()

    tracemalloc.start()
    tracemalloc.reset_peak()
    count = 0
    for _entry in iter_entries(path):
        count += 1
    peak_stream = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    assert count == 20_000
    assert peak_stream < peak_list, (
        f"流式读取的峰值 {peak_stream} 应低于一次性加载 {peak_list}")
