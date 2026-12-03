"""Durable team-state store port.

The task runtime coordinates teams but must not depend on a concrete storage
adapter.  Composition binds ``LocalTeamStore`` (or any other durable backend) to
this port.
"""

from __future__ import annotations

from typing import Callable, Protocol

from .team import TeamState


class TeamStorePort(Protocol):
    """Minimal durable access surface used by team coordination."""

    def get(self, team_id: str) -> TeamState | None: ...

    def list(self) -> tuple[TeamState, ...]: ...

    def put(self, state: TeamState) -> TeamState: ...

    def mutate(
        self,
        team_id: str,
        update: Callable[[TeamState], TeamState],
    ) -> TeamState: ...


__all__ = ["TeamStorePort"]
