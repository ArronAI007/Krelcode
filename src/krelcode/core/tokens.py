"""零依赖 token 估算。

预算与可观测性共用同一套启发式，避免 Provider 适配器与 Agent 层各自
维护不同的请求大小口径。启发式只用于上下文管理与成本量级判断，不用于
计费或精确 tokenizer 对齐。
"""

from __future__ import annotations

import json
from typing import Iterable

from .messages import Message

CHARS_PER_TOKEN = 4


def is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x4E00 <= cp <= 0x9FFF      # 汉字
        or 0x3400 <= cp <= 0x4DBF   # 扩展 A
        or 0x3040 <= cp <= 0x30FF   # 日文假名
        or 0xAC00 <= cp <= 0xD7AF   # 韩文
        or 0xFF00 <= cp <= 0xFFEF   # 全角
    )


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = sum(1 for ch in text if is_cjk(ch))
    other = len(text) - cjk
    return cjk + (other + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def estimate_message_tokens(message: Message) -> int:
    total = 4  # 每条消息的结构性开销（role/分隔符）
    total += estimate_text_tokens(message.content or "")
    if message.tool_calls:
        try:
            raw = json.dumps(
                [(tc.name, tc.arguments) for tc in message.tool_calls],
                ensure_ascii=False,
            )
        except (TypeError, ValueError):
            raw = repr(message.tool_calls)
        total += estimate_text_tokens(raw)
    return total


def estimate_history_tokens(history: Iterable[Message]) -> int:
    return sum(estimate_message_tokens(message) for message in history)


def _message_signature(message: Message) -> tuple[object, ...]:
    """Cheap identity signature for cache invalidation.

    Strings and containers are replaced rather than mutated in the turn loop;
    comparing object identity avoids re-scanning long tool output on every
    step while still detecting the common in-place content replacement.
    """
    calls = tuple(
        (call.id, call.name, id(call.arguments))
        for call in (message.tool_calls or ())
    )
    return (
        message.role,
        id(message.content),
        calls,
        id(message.tool_blocks),
        id(message.images),
        id(message.provider_meta),
        id(message.tool_meta),
    )


class MessageTokenCache:
    """Per-message token cache for repeated budget/usage snapshots.

    A turn re-estimates the same history several times per step.  Keeping the
    last estimate per message changes that from O(steps × history text) to
    O(new messages + history length).  The cache holds the message object, so
    CPython cannot recycle an ``id`` while an entry is live.
    """

    def __init__(self) -> None:
        self._entries: dict[int, tuple[tuple[object, ...], int, Message]] = {}

    def clear(self) -> None:
        self._entries.clear()

    def tokens(self, message: Message) -> int:
        key = id(message)
        signature = _message_signature(message)
        cached = self._entries.get(key)
        if (
            cached is not None
            and cached[0] == signature
            and cached[2] is message
        ):
            return cached[1]
        value = estimate_message_tokens(message)
        self._entries[key] = (signature, value, message)
        return value

    def total(self, history: Iterable[Message]) -> int:
        return sum(self.tokens(message) for message in history)


__all__ = [
    "CHARS_PER_TOKEN",
    "MessageTokenCache",
    "estimate_history_tokens",
    "estimate_message_tokens",
    "estimate_text_tokens",
    "is_cjk",
]
