"""零依赖 token 估算。

预算与可观测性共用同一套启发式，避免 Provider 适配器与 Agent 层各自
维护不同的请求大小口径。启发式只用于上下文管理与成本量级判断，不用于
计费或精确 tokenizer 对齐。
"""

from __future__ import annotations

import json
import re
from typing import Iterable

from .image_tokens import estimate_image_tokens
from .messages import ImageBlock, Message, TextBlock

#: 估算口径版本。口径（换算法、计价范围）变化时 +1。
#: 缓存层（HistoryMetricsCache）据此失效，避免长驻进程把旧口径数字带过来。
ESTIMATE_VERSION = 2

CHARS_PER_TOKEN = 4


#: 与 ``is_cjk`` 的码点范围严格一致的字符类：
#: 汉字 / 扩展 A / 日文假名 / 韩文 / 全角。保持两处同步（测试锁定等价性）。
_CJK_CLASS = (
    "[\u3400-\u4dbf"    # 扩展 A
    "\u4e00-\u9fff"     # 汉字
    "\u3040-\u30ff"     # 日文假名
    "\uac00-\ud7af"     # 韩文
    "\uff00-\uffef]"    # 全角
)
_CJK_RE = re.compile(_CJK_CLASS)


def is_cjk(ch: str) -> bool:
    return bool(_CJK_RE.fullmatch(ch))


def estimate_text_tokens(text: str) -> int:
    """估算文本 token：CJK 按 1 字 1 token，其余按字符数/4 向上取整。

    实现要点（性能）：逐字符调用 ``is_cjk`` 在 0.88 MB 文本上要 ~0.5 s，而它出现在
    每一步的上下文判断里。这里改成字符类在 C 层扫描，并先用 ``isascii()``
    走 O(1) 快路径（代码/JSON/日志这类纯 ASCII 内容是绝大多数）。
    结果与逐字符实现**逐值相等**，由 ``tests/test_token_estimate_parity.py`` 锁定。
    """
    if not text:
        return 0
    size = len(text)
    if text.isascii():
        return (size + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN
    cjk = len(_CJK_RE.findall(text))
    other = size - cjk
    return cjk + (other + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def estimate_message_tokens(message: Message) -> int:
    """一条消息的估算（正文 + tool_calls + 图片 + 结构化块）。

    纯文本消息的返回值与引入图片/块计价之前**完全一致**（只在有图片/块时新增分量）。

    ``tool_blocks`` 在 wire 转换里**替代** ``content``（见各 provider adapter），
    因此有块时只算块，否则会双计。
    """
    total = 4  # 每条消息的结构性开销（role/分隔符）
    if message.tool_blocks:
        total += estimate_tool_blocks_tokens(message.tool_blocks)
    else:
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
    total += estimate_images_tokens(message.images or ())
    return total


def estimate_images_tokens(images: Iterable[object]) -> int:
    """图片合计：保守侧（未知格式取上界，绝不计 0）。"""
    total = 0
    for image in images:
        media_type = str(getattr(image, "media_type", "") or "")
        data = str(getattr(image, "data_b64", "") or "")
        total += estimate_image_tokens(media_type, data).tokens
    return total


def estimate_tool_blocks_tokens(blocks: Iterable[object]) -> int:
    """结构化工具块合计：文本按文本计价，图片按图片计价。"""
    total = 0
    for block in blocks:
        if isinstance(block, TextBlock):
            total += estimate_text_tokens(block.text or "")
        elif isinstance(block, ImageBlock):
            total += estimate_image_tokens(
                block.media_type, block.data_b64).tokens
        else:
            total += 4 + estimate_text_tokens(repr(block))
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
        self._version = ESTIMATE_VERSION

    def clear(self) -> None:
        self._entries.clear()
        self._version = ESTIMATE_VERSION

    def tokens(self, message: Message) -> int:
        if self._version != ESTIMATE_VERSION:
            # 口径变了：旧数字不可信（HistoryMetricsCache 同理）
            self.clear()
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
    "ESTIMATE_VERSION",
    "CHARS_PER_TOKEN",
    "MessageTokenCache",
    "estimate_history_tokens",
    "estimate_message_tokens",
    "estimate_text_tokens",
    "is_cjk",
]
