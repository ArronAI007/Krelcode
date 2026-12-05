"""Entry-level tree: recorder records, tree rebuilds history, render marks current."""

from __future__ import annotations

from pathlib import Path

from krelcode.core.messages import Message
from krelcode.session.entry_tree import (
    build_entry_tree,
    entry_history,
    flatten_entry_tree,
    load_entry_records,
    render_entry_tree,
)
from krelcode.session.recorder import SessionRecorder


def test_recorder_writes_parent_linked_entries(tmp_path: Path) -> None:
    history = [
        Message.system("sys"),
        Message.user("task"),
        Message.assistant("done"),
    ]
    path = tmp_path / "s.jsonl"
    recorder = SessionRecorder(path, lambda: history)
    recorder.flush_history()

    records = load_entry_records(path)
    assert [record["history_index"] for record in records] == [0, 1, 2]
    assert records[1]["parent_entry_id"] == records[0]["entry_id"]
    assert records[2]["parent_entry_id"] == records[1]["entry_id"]
    assert recorder.current_entry_id == records[-1]["entry_id"]

    roots = build_entry_tree(records)
    flat = flatten_entry_tree(roots)
    assert [node.role for node in flat] == ["system", "user", "assistant"]
    rebuilt = entry_history(flat[-1], roots)
    assert [message.content for message in rebuilt] == ["sys", "task", "done"]
    assert "* assistant" in "\n".join(
        render_entry_tree(roots, current_id=flat[-1].entry_id))


def test_rewind_truncates_entry_chain_without_reusing_ids(tmp_path: Path) -> None:
    history = [
        Message.system("sys"),
        Message.user("task"),
        Message.assistant("done"),
    ]
    path = tmp_path / "s.jsonl"
    recorder = SessionRecorder(path, lambda: history)
    recorder.flush_history()
    first_ids = [record["entry_id"] for record in load_entry_records(path)]

    del history[1:]
    history.append(Message.user("next"))
    history.append(Message.assistant("ok"))
    recorder.flush_history()

    records = load_entry_records(path)
    new = [record for record in records if record["entry_id"] not in first_ids]
    assert new
    # rewind 后新 entry 的父节点链在截断点之后重建，且 id 不复用。
    assert new[0]["parent_entry_id"] == first_ids[0]
    assert all(record["entry_id"] not in first_ids for record in new)


def test_compaction_and_branch_summary_are_entry_nodes(tmp_path: Path) -> None:
    from types import SimpleNamespace

    history = [Message.system("sys"), Message.user("task")]
    path = tmp_path / "s.jsonl"
    recorder = SessionRecorder(path, lambda: history)
    recorder.flush_history()

    recorder.record_branch_summary("left branch summary", to_turn="other")
    recorder.record_compaction(SimpleNamespace(
        before_tokens=12000, after_tokens=4000, strategy="structured",
        generation=2, checkpoint_id="ck-1", summary="compacted handoff"))

    roots = build_entry_tree(load_entry_records(path))
    flat = flatten_entry_tree(roots)
    kinds = [node.kind for node in flat]
    assert kinds == ["message", "message", "branch_summary", "compaction"]
    assert flat[2].parent_id == flat[1].entry_id
    assert flat[3].parent_id == flat[2].entry_id
    assert flat[3].payload["summary"] == "compacted handoff"
    assert recorder.current_entry_id == flat[3].entry_id


def test_compaction_entry_replays_summary_instead_of_old_history(tmp_path: Path) -> None:
    from types import SimpleNamespace

    history = [Message.system("sys"), Message.user("very long old task"),
               Message.assistant("old answer")]
    path = tmp_path / "s.jsonl"
    recorder = SessionRecorder(path, lambda: history)
    recorder.flush_history()
    recorder.record_compaction(SimpleNamespace(
        before_tokens=12000, after_tokens=4000, strategy="structured",
        generation=1, checkpoint_id="ck-1", summary="[上下文摘要] v2 compacted"))

    roots = build_entry_tree(load_entry_records(path))
    compaction = next(
        node for node in flatten_entry_tree(roots) if node.kind == "compaction")
    rebuilt = entry_history(compaction, roots)

    assert [message.role for message in rebuilt] == ["system", "user"]
    assert rebuilt[0].content == "sys"
    assert rebuilt[1].content == "[上下文摘要] v2 compacted"
    assert all("very long old task" not in (m.content or "") for m in rebuilt)
