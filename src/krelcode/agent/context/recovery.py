"""Shared compaction recovery used by all Agent Loop trigger paths."""

from __future__ import annotations

from typing import Any


async def recover_context(
    host: Any,
    *,
    trigger: str,
) -> None:
    """Run one deterministic microcompact + forced structured compact."""
    snapshot = getattr(host, "last_context_snapshot", None)
    microcompact = getattr(host, "microcompact_tools", None)
    if callable(microcompact):
        await microcompact(trigger=trigger)
    compress = getattr(host, "compress_context", None)
    if not callable(compress):
        return
    await compress(
        force=True,
        request_tokens=(
            snapshot.estimated_input_tokens
            if snapshot is not None else None),
        output_reserve_tokens=(
            snapshot.output_reserve_tokens
            if snapshot is not None else 0),
        model_context_window=(
            snapshot.model_context_window
            if snapshot is not None else None),
    )


__all__ = ["recover_context"]
