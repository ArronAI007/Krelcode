"""Branch summaries retain the abandoned branch as bounded background."""

from __future__ import annotations

from krelcode.core.messages import Message, ToolCall
from krelcode.session.branch_summary import (
    BRANCH_SUMMARY_PREFIX,
    abandoned_suffix,
    summarize_branch,
)


def test_summarize_branch_extracts_goal_progress_and_files() -> None:
    messages = [
        Message.user("修复登录 bug"),
        Message.assistant(tool_calls=[
            ToolCall("c1", "edit_file", {"path": "auth.py"})]),
        Message.assistant("已修改 auth.py，但测试还没跑"),
    ]

    summary = summarize_branch(messages, from_turn="3", to_turn="turn-5")

    assert summary.startswith(BRANCH_SUMMARY_PREFIX)
    assert "修复登录 bug" in summary
    assert "auth.py" in summary
    assert "测试还没跑" in summary
    assert "turn 3" in summary


def test_abandoned_suffix_requires_prefix_match() -> None:
    keep = [Message.system("sys"), Message.user("a")]
    history = [*keep, Message.assistant("b")]

    assert abandoned_suffix(history, keep) == (Message.assistant("b"),)
    assert abandoned_suffix(history, [Message.system("different")]) == ()
