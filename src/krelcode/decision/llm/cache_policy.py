"""Per-request prompt-cache policy.

Compaction/summary requests are one-off: writing a provider cache prefix for
them is wasted work. A ContextVar lets the context manager suppress cache
markers without widening the provider port or mutating provider state.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import TYPE_CHECKING, Iterator, Optional, Sequence

if TYPE_CHECKING:
    from krelcode.core.messages import Message
    from .base import LLMProvider, StreamFinished, ToolSpec

_SUPPRESS_PROMPT_CACHE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "krelcode_suppress_prompt_cache", default=False)


def is_prompt_cache_suppressed() -> bool:
    return bool(_SUPPRESS_PROMPT_CACHE.get())


@contextmanager
def suppress_prompt_cache() -> Iterator[None]:
    token = _SUPPRESS_PROMPT_CACHE.set(True)
    try:
        yield
    finally:
        _SUPPRESS_PROMPT_CACHE.reset(token)


async def collect_without_cache(
    provider: "LLMProvider",
    messages: Sequence["Message"],
    tools: Optional[Sequence["ToolSpec"]] = None,
) -> "StreamFinished":
    """Consume a provider stream with prompt-cache markers suppressed."""
    from .base import collect

    with suppress_prompt_cache():
        return await collect(provider, messages, tools)


__all__ = [
    "collect_without_cache",
    "is_prompt_cache_suppressed",
    "suppress_prompt_cache",
]
