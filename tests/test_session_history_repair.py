"""会话历史载入修复（US1，见 quickstart.md §4 / contracts/history-repair.md）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

from krelcode.core.messages import (
    Message,
    repair_history,
    sanitize_history,
    unpaired_tool_calls,
)
from krelcode.state.session.session_files import load_history, load_history_report


def _call(call_id: str = "c1") -> Message:
    from krelcode.core.messages import ToolCall

    return Message.assistant(
        "", tool_calls=[ToolCall(id=call_id, name="bash", arguments={})])


def test_dangling_tool_calls_repaired() -> None:
    history: List[Message] = [
        Message.user("改一下配置"),
        Message.assistant("我来改"),
        _call("c1"),
    ]
    report = repair_history(history)

    assert report.repaired is True
    assert report.dropped_tool_calls == 1
    assert report.dropped_tool_results == 0
    assert history[-1].role == "assistant" and not history[-1].tool_calls
    assert unpaired_tool_calls(history) == 0, "修复后协议必须合法"
    assert report.detail, "修复必须给出可见说明"


def test_orphan_tool_results_dropped_and_counted() -> None:
    history: List[Message] = [
        Message.user("跑测试"),
        Message.tool_result("c1", "输出", tool_name="bash"),
        Message.tool_result("c2", "输出", tool_name="bash"),
    ]
    report = repair_history(history)

    assert report.dropped_tool_results == 2
    assert history == [history[0]], "只保留到最后一个 user"
    assert any("工具结果" in item for item in report.detail)


def test_repair_only_touches_tail() -> None:
    history: List[Message] = [
        Message.user("第一轮"),
        Message.assistant("第一轮回答"),
        Message.user("第二轮"),
        _call("c2"),
        Message.tool_result("c2", "ok", tool_name="bash"),
        _call("c3"),
    ]
    before = [message.content for message in history[:3]]
    report = repair_history(history)

    assert [message.content for message in history[:3]] == before
    # 级联弹出：c3（无结果）、c2 的结果、c2（其结果的宿主）——只动尾部。
    assert report.dropped_tool_calls == 2
    assert report.dropped_tool_results == 1
    assert history[-1].role == "user"


def test_sanitize_history_still_works() -> None:
    history: List[Message] = [Message.user("x"), _call("c1")]
    assert sanitize_history(history) is None
    assert history[-1].role == "user"


def test_truncated_session_line_counted(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    good = json.dumps({"type": "history", "messages": []}, ensure_ascii=False)
    path.write_text(good + "\n" + '{"type": "history", "messages": [', encoding="utf-8")

    messages, report = load_history_report(path)

    assert messages == []
    assert report.dropped_records == 1
    assert report.repaired is True
    assert any("损坏记录" in item for item in report.detail)
    assert load_history(path) == [], "兼容包装仍返回消息列表"


def test_legacy_session_without_damage_is_untouched(tmp_path: Path) -> None:
    path = tmp_path / "clean.jsonl"
    path.write_text(
        json.dumps({"type": "history", "messages": []}) + "\n",
        encoding="utf-8",
    )
    _messages, report = load_history_report(path)
    assert report.repaired is False
    assert report.detail == ()


def test_unpaired_tool_calls_scan_is_full_history() -> None:
    history: List[Message] = [
        Message.user("a"),
        _call("c1"),
        Message.tool_result("c1", "ok", tool_name="bash"),
        _call("c2"),
        Message.tool_result("c2", "ok", tool_name="bash"),
        _call("c3"),
    ]
    assert unpaired_tool_calls(history) == 1
