"""Compaction savings attribution (pure, content-free).

从 ``compression.py`` 拆出：这两条只做"压缩前后 token 差值归因"，与压缩流程无关，
拆开后压缩模块的体积棘轮不再被展示逻辑拖住。
"""

from __future__ import annotations

from typing import Sequence, Tuple

from krelcode.core.messages import Message
from krelcode.core.tokens import estimate_history_tokens


def tool_result_tokens(messages: Sequence[Message]) -> int:
    """tool 结果消息的估算合计。"""
    total = 0
    for message in messages:
        if message.role == "tool":
            total += estimate_history_tokens([message])
    return total


def source_savings(
    before: Sequence[Message], after: Sequence[Message],
) -> Tuple[Tuple[str, int], ...]:
    before_tokens = estimate_history_tokens(list(before))
    after_tokens = estimate_history_tokens(list(after))
    return source_savings_from_counts(
        before_tokens=before_tokens,
        after_tokens=after_tokens,
        before_tool_tokens=tool_result_tokens(before),
        after_tool_tokens=tool_result_tokens(after),
    )


def source_savings_from_counts(
    *,
    before_tokens: int,
    after_tokens: int,
    before_tool_tokens: int,
    after_tool_tokens: int,
) -> Tuple[Tuple[str, int], ...]:
    tool_saved = max(0, before_tool_tokens - after_tool_tokens)
    conversation_before = max(0, before_tokens - before_tool_tokens)
    conversation_after = max(0, after_tokens - after_tool_tokens)
    conversation_saved = max(0, conversation_before - conversation_after)
    return (
        ("tool_results", tool_saved),
        ("conversation", conversation_saved),
        ("total", max(0, before_tokens - after_tokens)),
    )


__all__ = ["source_savings", "source_savings_from_counts", "tool_result_tokens"]
