"""Compaction savings attribution (pure, content-free).

从 ``compression.py`` 拆出：这两条只做"压缩前后 token 差值归因"，与压缩流程无关，
拆开后压缩模块的体积棘轮不再被展示逻辑拖住。
"""

from __future__ import annotations

from typing import Iterable, Sequence, Tuple

from krelcode.core.messages import Message
from krelcode.core.tokens import (
    MessageTokenCache,
    estimate_history_tokens,
)


class TokenMeter:
    """One compaction's token accounting, with the per-message cache attached.

    A compaction used to re-estimate the same history ~6 times (preview before,
    preview copy before/after, savings ×2, commit before/after).  The cache
    makes the repeats O(1) per message; the estimator itself is
    signature-keyed, so in-place content replacement still invalidates.
    """

    def __init__(self, cache: MessageTokenCache | None = None) -> None:
        self._cache = cache if cache is not None else MessageTokenCache()

    def message(self, message: Message) -> int:
        return self._cache.tokens(message)

    def tokens(self, messages: Iterable[Message]) -> int:
        return sum(self.message(message) for message in messages)

    def tool_tokens(self, messages: Iterable[Message]) -> int:
        return sum(
            self.message(message) for message in messages
            if message.role == "tool")

    def savings(
        self, before: Sequence[Message], after: Sequence[Message],
    ) -> Tuple[Tuple[str, int], ...]:
        return source_savings_from_counts(
            before_tokens=self.tokens(before),
            after_tokens=self.tokens(after),
            before_tool_tokens=self.tool_tokens(before),
            after_tool_tokens=self.tool_tokens(after),
        )

    def clear(self) -> None:
        self._cache.clear()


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


__all__ = [
    "TokenMeter",
    "source_savings",
    "source_savings_from_counts",
    "tool_result_tokens",
]
