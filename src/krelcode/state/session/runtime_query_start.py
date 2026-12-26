"""Shared compatibility helper for Environment-aware query startup."""

from __future__ import annotations

from typing import Any, cast

from krelcode.decision.agent.turn.entry.query import QuerySession


async def start_runtime_query(
    runtime: object,
    message: str,
    **kwargs: Any,
) -> QuerySession:
    starter = getattr(runtime, "start_query_with_environment", None)
    if callable(starter):
        return cast(QuerySession, await starter(message, **kwargs))
    start = getattr(runtime, "start_query", None)
    if not callable(start):
        raise RuntimeError("Runtime 未提供 start_query")
    return cast(QuerySession, start(message, **kwargs))


__all__ = ["start_runtime_query"]
