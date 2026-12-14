"""Compatibility facade for transactional state snapshots."""

from __future__ import annotations

from ..storage.state_store import (
    STATE_LEGACY_VERSION,
    STATE_LEGACY_VERSION as STATE_CHECKPOINT_VERSION,
    STATE_TRANSACTION_VERSION,
    LocalTransactionalStateStore as LocalStateCheckpointStore,
)


__all__ = [
    "LocalStateCheckpointStore",
    "STATE_CHECKPOINT_VERSION",
    "STATE_LEGACY_VERSION",
    "STATE_TRANSACTION_VERSION",
]
