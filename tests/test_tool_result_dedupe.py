"""窗口内重复工具结果合并：保留最新、不删消息、幂等、计数可见（Wave C / US3）。"""

from __future__ import annotations

from krelcode.agent.context.tool_microcompact import (
    COMPACTED_PREFIX,
    DEDUPE_PREFIX,
    ToolMicrocompactor,
)
from krelcode.core.messages import Message, ToolCall


def _history(contents: list[tuple[str, str]]) -> list[Message]:
    """`(tool_name, content)` 序列 → 带配对的历史。"""
    history: list[Message] = [Message.system("SYS"), Message.user("读文件")]
    for index, (tool_name, content) in enumerate(contents):
        call_id = f"c{index}"
        history.append(Message.assistant(tool_calls=[
            ToolCall(call_id, tool_name, {"path": "a.py"})]))
        history.append(Message.tool_result(
            call_id, content, tool_name=tool_name))
    return history


def test_identical_results_are_merged() -> None:
    body = "f" * 600
    history = _history([("read_file", body), ("read_file", body)])
    compactor = ToolMicrocompactor(keep_recent=1)
    report = compactor.compact(history)
    tools = [m for m in history if m.role == "tool"]
    assert tools[0].content.startswith(DEDUPE_PREFIX), "旧的那条要变成标记"
    assert tools[1].content == body, "最新一条必须保留原文"
    assert report.deduped_count == 1
    assert report.deduped_saved_tokens > 0
    assert report.duplicates[0].kept_index > report.duplicates[0].superseded_index
    assert report.changed


def test_different_versions_are_kept() -> None:
    history = _history([
        ("read_file", "a" * 600),
        ("read_file", "b" * 600),
    ])
    report = ToolMicrocompactor(keep_recent=2).compact(history)  # 关掉驱逐干扰
    assert report.deduped_count == 0
    assert [m.content for m in history if m.role == "tool"] == ["a" * 600, "b" * 600]


def test_different_tools_are_not_merged() -> None:
    body = "c" * 600
    history = _history([("read_file", body), ("grep", body)])
    report = ToolMicrocompactor(keep_recent=2).compact(history)
    assert report.deduped_count == 0


def test_latest_result_is_never_merged() -> None:
    body = "d" * 600
    history = _history([
        ("read_file", body), ("read_file", body), ("read_file", body)])
    report = ToolMicrocompactor(keep_recent=1).compact(history)
    tools = [m for m in history if m.role == "tool"]
    assert tools[-1].content == body
    assert report.deduped_count == 2
    assert all(item.kept_index == len(history) - 1 for item in report.duplicates)


def test_dedupe_is_idempotent() -> None:
    body = "e" * 600
    history = _history([("read_file", body), ("read_file", body)])
    compactor = ToolMicrocompactor(keep_recent=1)
    assert compactor.compact(history).deduped_count == 1
    assert compactor.compact(history).deduped_count == 0, "第二次不得重复计数"


def test_messages_are_never_removed() -> None:
    body = "g" * 600
    history = _history([("read_file", body), ("read_file", body)])
    roles = [m.role for m in history]
    ToolMicrocompactor(keep_recent=1).compact(history)
    assert [m.role for m in history] == roles
    assert len(history) == len(roles)


def test_report_record_exposes_counts() -> None:
    body = "h" * 600
    history = _history([("read_file", body), ("read_file", body)])
    report = ToolMicrocompactor(keep_recent=1).compact(history)
    record = report.as_record()
    assert record["deduped_count"] == 1
    assert record["deduped_saved_tokens"] > 0
    assert record["duplicates"][0]["tool_name"] == "read_file"


def test_dedupe_runs_before_eviction() -> None:
    """合并（无损）先于驱逐（有损）：被合并的标记不会再被驱逐计数。"""
    body = "i" * 900
    history = _history([
        ("read_file", body), ("read_file", body), ("read_file", "j" * 900)])
    report = ToolMicrocompactor(keep_recent=1).compact(history)
    assert report.deduped_count == 1
    assert report.compacted_count == 1, "只有那条不同内容的被驱逐"
    assert sum(
        m.content.startswith(COMPACTED_PREFIX) for m in history
        if m.role == "tool") == 1


def test_already_compacted_results_are_skipped() -> None:
    marker = f"{DEDUPE_PREFIX}：与后一条内容相同"
    history = _history([("read_file", marker * 20), ("read_file", marker * 20)])
    report = ToolMicrocompactor(keep_recent=1).compact(history)
    assert report.deduped_count == 0


def test_small_duplicates_are_not_marked() -> None:
    """标记比原文还长时不做合并（合并反而更贵）。"""
    history = _history([("read_file", "tiny"), ("read_file", "tiny")])
    report = ToolMicrocompactor(keep_recent=1).compact(history)
    assert report.deduped_count == 0


def test_identical_2k_results_save_at_least_40_percent() -> None:
    """SC-006：两条 2k 相同结果，重复部分的 token 占用下降 ≥ 40%。"""
    body = ("line of tool output\n" * 200)[:2_048]
    history = _history([("read_file", body), ("read_file", body)])
    compactor = ToolMicrocompactor(keep_recent=2)  # 关掉驱逐，只测合并
    report = compactor.compact(history)
    before = report.before_tokens
    assert report.deduped_count == 1
    assert report.deduped_saved_tokens / max(1, before) >= 0.4, (
        f"saved {report.deduped_saved_tokens} of {before} tokens")


def test_different_versions_save_nothing() -> None:
    """SC-006 反向：不同内容不合并，节省必须为 0。"""
    history = _history([
        ("read_file", "a" * 2_000), ("read_file", "b" * 2_000)])
    report = ToolMicrocompactor(keep_recent=2).compact(history)
    assert report.deduped_count == 0
    assert report.deduped_saved_tokens == 0
