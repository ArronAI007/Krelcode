"""Delegation grant store used by subagent memory sharing."""

from __future__ import annotations

from dataclasses import replace
from krelcode.contracts.delegation_verification import DelegationGrant


class _MemoryDelegationGrantStore:
    """Ephemeral fallback for embedders; production injects durable storage."""

    def __init__(self) -> None:
        self._grants: dict[str, DelegationGrant] = {}

    def put(self, grant: DelegationGrant) -> DelegationGrant:
        self._grants[grant.grant_id] = grant
        return grant

    def get(self, grant_id: str) -> DelegationGrant | None:
        return self._grants.get(str(grant_id or ""))

    def for_contract(self, delegation_id: str) -> DelegationGrant | None:
        matches = sorted(
            (
                item for item in self._grants.values()
                if item.delegation_id == delegation_id
            ),
            key=lambda item: item.issued_at,
            reverse=True,
        )
        return matches[0] if matches else None

    def revoke(self, grant_id: str, *, revoked_at: float) -> bool:
        current = self.get(grant_id)
        if current is None:
            return False
        self._grants[current.grant_id] = replace(
            current, revoked_at=revoked_at)
        return True
