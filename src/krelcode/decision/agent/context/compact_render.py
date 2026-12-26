"""Rendering helpers for compaction summaries and split-turn cuts."""

from __future__ import annotations

from typing import List, Optional, Sequence, Tuple

from krelcode.core.messages import Message
from krelcode.core.tokens import estimate_text_tokens
from krelcode.decision.agent.value_utils import short_json
from .compact_summary import is_compact_summary_message

MAX_MESSAGE_RENDER_CHARS = 2_000


def _render_one(message: Message, max_chars: int) -> str:
    parts = [f"[{message.role}]"]
    if message.content:
        content = message.content
        if len(content) > max_chars:
            content = (
                content[:max_chars]
                + f"…[截断，原长 {len(message.content)}]"
            )
        parts.append(content)
    if message.tool_calls:
        calls = ", ".join(
            f"{tc.name}({short_json(tc.arguments)})"
            for tc in message.tool_calls)
        parts.append(f"调用工具: {calls}")
    return " ".join(parts)


def render_message(
    message: Message,
    max_chars: int = MAX_MESSAGE_RENDER_CHARS,
) -> Tuple[str, bool]:
    """渲染单条消息，并报告是否发生截断（截断必须可计数，不能静默）。"""
    content = message.content or ""
    truncated = bool(content) and len(content) > max_chars
    return _render_one(message, max_chars), truncated


def render_messages(
    messages: Sequence[Message],
    max_chars: int = MAX_MESSAGE_RENDER_CHARS,
    *,
    max_total_tokens: int = 0,
) -> str:
    """Render summarized history; optionally keep the newest within a budget."""
    if max_total_tokens <= 0:
        return "\n".join(_render_one(message, max_chars) for message in messages)
    selected: List[str] = []
    total = 0
    omitted = 0
    for message in reversed(messages):
        rendered = _render_one(message, max_chars)
        tokens = estimate_text_tokens(rendered)
        if selected and total + tokens > max_total_tokens:
            break
        selected.append(rendered)
        total += tokens
    omitted = len(messages) - len(selected)
    selected.reverse()
    if omitted:
        selected.insert(0, f"[更早的 {omitted} 条消息已省略]")
    return "\n".join(selected)


def split_turn_cut(
    history: Sequence[Message],
    active_start: int,
    requested: int,
) -> Optional[int]:
    """Pick an assistant cut inside one oversized active turn, if possible."""
    if active_start >= len(history):
        return None
    candidates = [
        index for index in range(active_start + 1, len(history))
        if history[index].role == "assistant"
        and not is_compact_summary_message(history[index].content)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda index: (abs(index - requested), -index))


__all__ = [
    "MAX_MESSAGE_RENDER_CHARS",
    "render_message",
    "render_messages",
    "split_turn_cut",
]
