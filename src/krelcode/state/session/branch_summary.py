"""Deterministic summaries of an abandoned conversation branch."""

from __future__ import annotations

from typing import Iterable, Sequence

from krelcode.core.messages import Message

BRANCH_SUMMARY_PREFIX = "[分支摘要] "
MAX_BRANCH_SUMMARY_CHARS = 2_000


def _clip(text: object, limit: int) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def summarize_branch(
    messages: Sequence[Message],
    *,
    from_turn: str = "",
    to_turn: str = "",
    max_chars: int = MAX_BRANCH_SUMMARY_CHARS,
) -> str:
    """Summarize what was left behind without calling the model."""
    if not messages:
        return ""
    goals = [
        _clip(message.content, 300)
        for message in messages
        if message.role == "user" and message.content
    ][-3:]
    progress = [
        _clip(message.content, 240)
        for message in messages
        if message.role == "assistant" and message.content
    ][-5:]
    paths: list[str] = []
    for message in messages:
        for call in message.tool_calls or ():
            path = str(call.arguments.get("path") or "").strip()
            if path and path not in paths:
                paths.append(path)
    lines = [BRANCH_SUMMARY_PREFIX + "以下内容来自已离开的分支，仅作背景，不要重复执行。"]
    if from_turn or to_turn:
        lines.append(f"范围: turn {from_turn or '?'} → {to_turn or '当前'}")
    if goals:
        lines.append("目标: " + " / ".join(goals))
    if progress:
        lines.append("进展: " + " / ".join(progress))
    if paths:
        lines.append("涉及文件: " + ", ".join(paths[:20]))
    summary = "\n".join(lines)
    if len(summary) > max_chars:
        summary = summary[: max(0, max_chars - 1)] + "…"
    return summary


def abandoned_suffix(
    history: Sequence[Message],
    keep: Sequence[Message],
) -> tuple[Message, ...]:
    """Return the messages after a prefix, or the whole history if it changed."""
    if len(history) <= len(keep):
        return ()
    if tuple(history[: len(keep)]) == tuple(keep):
        return tuple(history[len(keep):])
    return ()


__all__ = [
    "BRANCH_SUMMARY_PREFIX",
    "abandoned_suffix",
    "summarize_branch",
]
