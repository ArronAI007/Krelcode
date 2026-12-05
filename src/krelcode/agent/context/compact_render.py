"""Rendering helpers for compaction summaries and split-turn cuts."""

from __future__ import annotations

from typing import List, Optional, Sequence

from krelcode.core.messages import Message
from krelcode.agent.value_utils import short_json
from .compact_summary import is_compact_summary_message

MAX_MESSAGE_RENDER_CHARS = 2_000


def render_messages(
    messages: Sequence[Message],
    max_chars: int = MAX_MESSAGE_RENDER_CHARS,
) -> str:
    """Render summarized history as compact text for the summary LLM."""
    lines: List[str] = []
    for message in messages:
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
        lines.append(" ".join(parts))
    return "\n".join(lines)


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


__all__ = ["MAX_MESSAGE_RENDER_CHARS", "render_messages", "split_turn_cut"]
