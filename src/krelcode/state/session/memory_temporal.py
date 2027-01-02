"""Explicit temporal validity mixin for memory facts."""

from __future__ import annotations

# mypy: disable-error-code="attr-defined"
# Host: MemoryStoreStorageMixin (provides _load_scope/_replace_entry/_sanitize_metadata).

from dataclasses import replace
from typing import Optional

from krelcode.contracts.state_objects import StateObjectStatus
from .memory_base import MemoryStoreBase
from .memory_models import (
    MAX_WHY_CHARS,
    MEMORY_SCOPE_ORDER,
    MemoryClass,
    MemoryEntry,
    MemoryReviewState,
    MemoryScope,
    coerce_memory_class,
    coerce_memory_scope,
    memory_asset_active,
    memory_asset_allowed,
)
from .memory_time_utils import memory_temporally_active, timestamp_to_iso
from .memory_time_utils import memory_freshness
from .memory_utils import memory_entry_injection_needs_review, sanitize_memory_text


def memory_recall_allowed(
    entry: MemoryEntry,
    *,
    as_of: float | None = None,
    include_needs_review: bool = False,
    include_stale: bool = False,
    include_risky: bool = False,
    include_expired: bool = True,
    ttl_seconds: float | None = None,
) -> bool:
    """Gate current recall: paused entries do not reach the model or search."""
    if entry.review_state is MemoryReviewState.QUARANTINED:
        return False
    if (
        not include_risky
        and memory_entry_injection_needs_review(entry)
    ):
        return False
    if (
        not include_expired
        and memory_freshness(entry, ttl_seconds=ttl_seconds).expired
    ):
        return False
    if as_of is None:
        if (
            not include_needs_review
            and entry.review_state is MemoryReviewState.NEEDS_REVIEW
        ):
            return False
        if (
            not include_stale
            and StateObjectStatus(entry.lifecycle_status)
            is StateObjectStatus.STALE
        ):
            return False
    return True


def search_entry_allowed(
    entry: MemoryEntry,
    *,
    as_of: float | None,
    identity_filter: bool,
    principal_id: str = "",
    project_id: str = "",
    session_id: str = "",
    task_id: str = "",
    include_needs_review: bool = False,
    include_stale: bool = False,
    include_risky: bool = False,
    include_expired: bool = True,
    ttl_seconds: float | None = None,
) -> bool:
    """Apply lifecycle/identity/temporal visibility for one search entry."""
    if not memory_recall_allowed(
        entry,
        as_of=as_of,
        include_needs_review=include_needs_review,
        include_stale=include_stale,
        include_risky=include_risky,
        include_expired=include_expired,
        ttl_seconds=ttl_seconds,
    ):
        return False
    if entry.review_state is MemoryReviewState.QUARANTINED:
        return False
    if coerce_memory_class(entry.memory_class) is MemoryClass.WORKING:
        return False
    if as_of is None:
        if identity_filter:
            return memory_asset_allowed(
                entry,
                principal_id=principal_id,
                project_id=project_id,
                session_id=session_id,
                task_id=task_id,
            )
        return memory_asset_active(entry)
    if not memory_temporally_active(entry, at=as_of):
        return False
    asset = entry.asset
    if identity_filter and asset is not None:
        allowed, _reason = asset.allows_identity(
            principal_id=principal_id,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
            require_scope_context=any((
                principal_id, project_id,
                session_id, task_id,
            )),
        )
        return allowed
    return True


class MemoryStoreTemporalMixin(MemoryStoreBase):
    """Temporal validity mutation on top of the JSONL storage mixin."""

    def invalidate(
        self,
        entry_id: str,
        *,
        at: object | None = None,
        reason: str = "",
        scope: Optional[MemoryScope | str] = None,
        expected_revision: Optional[int] = None,
    ) -> Optional[MemoryEntry]:
        """Close a fact's validity window without deleting its history."""
        target = str(entry_id or "").strip()
        if not target:
            return None
        effective = timestamp_to_iso(at)
        selected = (
            (coerce_memory_scope(scope),)
            if scope is not None else MEMORY_SCOPE_ORDER)
        for current_scope in selected:
            entry = next(
                (item for item in self._load_scope(current_scope)
                 if item.id == target),
                None,
            )
            if entry is None:
                continue
            raw_metadata = self._sanitize_metadata({
                **dict(entry.metadata),
                "invalidated_at": effective,
                "invalidation_reason": sanitize_memory_text(
                    reason,
                    redactor=self.redactor,
                    max_chars=MAX_WHY_CHARS,
                ),
                "temporal_valid_to": effective,
            })
            metadata = (
                raw_metadata if isinstance(raw_metadata, dict)
                else dict(entry.metadata)
            )
            result: Optional[MemoryEntry] = self._replace_entry(replace(
                entry,
                valid_to=effective,
                metadata=metadata,
            ), expected_revision=expected_revision)
            return result
        return None


__all__ = [
    "MemoryStoreTemporalMixin",
    "memory_recall_allowed",
    "search_entry_allowed",
]
