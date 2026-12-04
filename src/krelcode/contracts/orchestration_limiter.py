"""Port for the orchestration-wide concurrency ceiling.

The limiter is *implemented* in the runtime layer (it needs to observe running
tasks), but both the agent side (subagents gating their spawn) and the runtime
side must agree on the shape. Keeping the protocol in ``contracts`` is what lets
``subagent`` stay independent of ``runtime`` — the architecture gate forbids that
dependency, and it is right to forbid it: a subagent should not know how tasks are
scheduled.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

__all__ = ["OrchestrationLimiterPort"]


@runtime_checkable
class OrchestrationLimiterPort(Protocol):
    """Two operations are enough: take a slot, give it back."""

    async def acquire_subagent(self) -> None: ...

    def release_subagent(self) -> None: ...
