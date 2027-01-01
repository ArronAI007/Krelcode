"""Memory outcome feedback and authoritative deletion lifecycle."""

from __future__ import annotations

import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from typing import Iterable, Mapping, Optional, Protocol

from krelcode.contracts.asset import AssetDeletionMode, AssetDeletionPlan, AssetRetention, AssetStatus
from krelcode.contracts.state_objects import DeletionMode, StateObjectStatus
from krelcode.decision.governance.asset_registry import AssetDependencyGraph
from .memory_base import MemoryStoreBase
from .memory_context import (
    record_entry_delete,
    record_entry_write,
    record_memory_failure,
)
from .memory_export import purge_memory_artifacts
from .memory_models import (
    MEMORY_SCOPE_ORDER,
    MemoryDeletionReport,
    MemoryEntry,
    MemoryReviewState,
    MemoryScope,
    MemoryStabilityLayer,
    coerce_memory_scope,
)
from .memory_tombstones import (
    MemoryTombstoneBlocked,
)


class MemoryLifecycleAction(str, Enum):
    KEEP = "keep"
    DECAY = "decay"
    ARCHIVE = "archive"
    BLOCK_READS = "block_reads"
    QUARANTINE = "quarantine"
    DELETE = "delete"
    LEGAL_HOLD = "legal_hold"


@dataclass(frozen=True)
class MemoryLifecycleDecision:
    action: MemoryLifecycleAction | str
    reason: str = ""
    deletion_mode: DeletionMode | str = DeletionMode.DECAY

    def __post_init__(self) -> None:
        object.__setattr__(self, "action", MemoryLifecycleAction(self.action))
        object.__setattr__(self, "deletion_mode", DeletionMode(
            self.deletion_mode))
        object.__setattr__(self, "reason", str(self.reason or ""))


@dataclass(frozen=True)
class MemoryLifecyclePolicy:
    """Memory retention rules with different decay for coding-memory layers.

    Project policy and user profile memory are deliberately not aged out by
    default. Code facts should be invalidated by revalidation; time-only
    deletion is reserved for episodic/event-preference memory or an explicit
    expiry configured by the caller.
    """

    event_preference_decay_after_seconds: float = 30 * 24 * 60 * 60
    event_preference_archive_after_seconds: float = 90 * 24 * 60 * 60
    event_preference_delete_after_seconds: float | None = None
    unspecified_decay_after_seconds: float = 30 * 24 * 60 * 60
    unspecified_archive_after_seconds: float = 180 * 24 * 60 * 60
    unspecified_delete_after_seconds: float | None = None
    quarantine_after_failures: int = 3
    hard_delete_requires_confirmation: bool = True

    def __post_init__(self) -> None:
        for name in (
            "event_preference_decay_after_seconds",
            "event_preference_archive_after_seconds",
            "unspecified_decay_after_seconds",
            "unspecified_archive_after_seconds",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        for name in (
            "event_preference_delete_after_seconds",
            "unspecified_delete_after_seconds",
        ):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, max(0.0, float(value)))
        object.__setattr__(
            self, "quarantine_after_failures",
            max(1, int(self.quarantine_after_failures)))
        object.__setattr__(
            self, "hard_delete_requires_confirmation",
            bool(self.hard_delete_requires_confirmation))

    def decide(
        self,
        entry: MemoryEntry,
        *,
        now: float | None = None,
    ) -> MemoryLifecycleDecision:
        status = StateObjectStatus(entry.lifecycle_status)
        if status in {
            StateObjectStatus.DELETED,
            StateObjectStatus.LEGAL_HOLD,
            StateObjectStatus.ARCHIVED,
            StateObjectStatus.SUPERSEDED,
            StateObjectStatus.READ_BLOCKED,
            StateObjectStatus.QUARANTINED,
        }:
            return MemoryLifecycleDecision(
                MemoryLifecycleAction.KEEP,
                reason=f"lifecycle already {status.value}",
            )
        asset = entry.asset
        if (
            entry.metadata.get("legal_hold") is True
            or (
                asset is not None
                and AssetRetention(asset.retention).value == "legal_hold"
            )
        ):
            return MemoryLifecycleDecision(
                MemoryLifecycleAction.LEGAL_HOLD,
                reason="legal hold",
                deletion_mode=DeletionMode.LEGAL_HOLD,
            )
        if entry.failure_count >= self.quarantine_after_failures:
            return MemoryLifecycleDecision(
                MemoryLifecycleAction.QUARANTINE,
                reason="repeated failed retrieval outcomes",
                deletion_mode=DeletionMode.QUARANTINE,
            )
        current = time.time() if now is None else float(now)
        age = max(0.0, current - _entry_timestamp(entry))
        layer = MemoryStabilityLayer(entry.stability_layer)
        if layer is MemoryStabilityLayer.EVENT_PREFERENCE:
            decay_after = self.event_preference_decay_after_seconds
            archive_after = self.event_preference_archive_after_seconds
            delete_after = self.event_preference_delete_after_seconds
        elif layer in {
            MemoryStabilityLayer.PROJECT_POLICY,
            MemoryStabilityLayer.PROFILE,
        }:
            decay_after = None
            archive_after = None
            delete_after = None
        else:
            decay_after = self.unspecified_decay_after_seconds
            archive_after = self.unspecified_archive_after_seconds
            delete_after = self.unspecified_delete_after_seconds
        expires_at = asset.expires_at if asset is not None else None
        if expires_at is not None and current >= float(expires_at):
            return MemoryLifecycleDecision(
                MemoryLifecycleAction.ARCHIVE,
                reason="asset retention expired",
                deletion_mode=DeletionMode.ARCHIVE,
            )
        if (
            delete_after is not None
            and age >= delete_after
        ):
            return MemoryLifecycleDecision(
                MemoryLifecycleAction.DELETE,
                reason="retention delete threshold reached",
                deletion_mode=DeletionMode.TOMBSTONE,
            )
        if archive_after is not None and age >= archive_after:
            return MemoryLifecycleDecision(
                MemoryLifecycleAction.ARCHIVE,
                reason="retention archive threshold reached",
                deletion_mode=DeletionMode.ARCHIVE,
            )
        if decay_after is not None and age >= decay_after:
            return MemoryLifecycleDecision(
                MemoryLifecycleAction.DECAY,
                reason="retention decay threshold reached",
                deletion_mode=DeletionMode.DECAY,
            )
        return MemoryLifecycleDecision(
            MemoryLifecycleAction.KEEP,
            reason="within active retention window",
        )
@dataclass(frozen=True)
class MemoryLifecycleReapResult:
    processed: int = 0
    decayed: tuple[str, ...] = ()
    archived: tuple[str, ...] = ()
    read_blocked: tuple[str, ...] = ()
    quarantined: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    legal_hold: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    dry_run: bool = False
    def to_dict(self) -> dict[str, object]:
        return {
            "processed": self.processed,
            "decayed": list(self.decayed),
            "archived": list(self.archived),
            "read_blocked": list(self.read_blocked),
            "quarantined": list(self.quarantined),
            "deleted": list(self.deleted),
            "legal_hold": list(self.legal_hold),
            "kept": list(self.kept),
            "errors": list(self.errors),
            "dry_run": self.dry_run,
        }

class _MemoryLifecycleStorePort(Protocol):
    def list(
        self,
        *,
        limit: int = 20,
        scopes: Iterable[MemoryScope | str] | None = None,
        include_inactive: bool = False,
    ) -> tuple[MemoryEntry, ...]: ...

    def apply_lifecycle(
        self,
        entry_id: str,
        *,
        mode: DeletionMode | str,
        reason: str = "",
        policy_version: str = "",
    ) -> MemoryEntry | None: ...

class MemoryLifecycleReaper:
    """Apply MemoryLifecyclePolicy to active and already-decayed entries."""

    def __init__(
        self,
        store: _MemoryLifecycleStorePort,
        *,
        policy: MemoryLifecyclePolicy | None = None,
    ) -> None:
        self.store = store
        self.policy = policy or MemoryLifecyclePolicy()

    def reap(
        self,
        *,
        now: float | None = None,
        scopes: Iterable[MemoryScope | str] | None = None,
        dry_run: bool = False,
        allow_hard_delete: bool = False,
        confirm_hard_delete: bool = False,
    ) -> MemoryLifecycleReapResult:
        entries = self.store.list(
            limit=0,
            scopes=scopes,
            include_inactive=True,
        )
        decayed: list[str] = []
        archived: list[str] = []
        read_blocked: list[str] = []
        quarantined: list[str] = []
        deleted: list[str] = []
        legal_hold: list[str] = []
        kept: list[str] = []
        errors: list[str] = []
        for entry in entries:
            decision = self.policy.decide(entry, now=now)
            action = MemoryLifecycleAction(decision.action)
            if action is MemoryLifecycleAction.KEEP:
                kept.append(entry.id)
                continue
            if action is MemoryLifecycleAction.LEGAL_HOLD:
                legal_hold.append(entry.id)
            elif action is MemoryLifecycleAction.DELETE:
                if not allow_hard_delete:
                    kept.append(entry.id)
                    continue
                if (
                    self.policy.hard_delete_requires_confirmation
                    and not confirm_hard_delete
                ):
                    errors.append(
                        f"{entry.id}: hard delete requires confirmation")
                    continue
                deleted.append(entry.id)
            elif action is MemoryLifecycleAction.DECAY:
                decayed.append(entry.id)
            elif action is MemoryLifecycleAction.ARCHIVE:
                archived.append(entry.id)
            elif action is MemoryLifecycleAction.BLOCK_READS:
                read_blocked.append(entry.id)
            elif action is MemoryLifecycleAction.QUARANTINE:
                quarantined.append(entry.id)
            if not dry_run:
                apply = getattr(self.store, "apply_lifecycle", None)
                if not callable(apply):
                    errors.append(f"{entry.id}: apply_lifecycle unavailable")
                    continue
                try:
                    apply(
                        entry.id,
                        mode=decision.deletion_mode,
                        reason=decision.reason,
                    )
                    if action is MemoryLifecycleAction.DELETE:
                        record_entry_delete(
                            self.store, entry, action="deleted",
                            reason=decision.reason)
                    else:
                        record_entry_write(
                            self.store, entry,
                            action=MemoryLifecycleAction(action).value,
                            source="memory_lifecycle",
                            reason=decision.reason)
                except Exception as exc:
                    errors.append(f"{entry.id}: {type(exc).__name__}: {exc}")
                    record_memory_failure(
                        self.store,
                        operation=(
                            "delete" if action is MemoryLifecycleAction.DELETE
                            else "write"),
                        action=(
                            "delete_failed"
                            if action is MemoryLifecycleAction.DELETE
                            else "write_failed"),
                        error=exc,
                        memory_id=entry.id,
                        scope=entry.scope_value,
                        kind=entry.kind_value,
                        source="memory_lifecycle",
                        reason=decision.reason,
                    )
        return MemoryLifecycleReapResult(
            processed=len(entries),
            decayed=tuple(decayed),
            archived=tuple(archived),
            read_blocked=tuple(read_blocked),
            quarantined=tuple(quarantined),
            deleted=tuple(deleted),
            legal_hold=tuple(legal_hold),
            kept=tuple(kept),
            errors=tuple(errors),
            dry_run=bool(dry_run),
        )

def _entry_timestamp(entry: MemoryEntry) -> float:
    for value in (
        entry.last_used_at,
        entry.last_verified_at,
        entry.updated_at,
        entry.created_at,
    ):
        if not value:
            continue
        try:
            return datetime.fromisoformat(value).timestamp()
        except (TypeError, ValueError):
            continue
    return 0.0

class MemoryStoreLifecycleMixin(MemoryStoreBase):
    def _replace_entry(
        self,
        entry: MemoryEntry,
        *,
        expected_revision: Optional[int] = None,
    ) -> MemoryEntry:
        raise NotImplementedError

    def assert_not_tombstoned(
        self,
        entry: MemoryEntry,
    ) -> None:
        registry = getattr(self, "tombstone_registry", None)
        if registry is None:
            return
        blocking = registry.find_blocking(entry)
        if blocking:
            raise MemoryTombstoneBlocked(
                entry.id,
                scope=entry.scope_value,
                tombstone_ids=tuple(item.tombstone_id for item in blocking),
            )

    def record_use(
        self,
        entry_id: str,
        *,
        success: bool,
        scope: Optional[MemoryScope | str] = None,
        verified_at: str = "",
    ) -> Optional[MemoryEntry]:
        """Record retrieval outcome and refresh lifecycle evidence."""
        target = str(entry_id).strip()
        if not target:
            return None
        selected = (
            (coerce_memory_scope(scope),)
            if scope is not None else MEMORY_SCOPE_ORDER)
        now = verified_at or datetime.now().astimezone().isoformat(
            timespec="seconds")
        for current_scope in selected:
            entry = next(
                (item for item in self._load_scope(current_scope)
                 if item.id == target),
                None,
            )
            if entry is None:
                continue
            failures = entry.failure_count + (0 if success else 1)
            review_state = (
                MemoryReviewState.NEEDS_REVIEW
                if failures >= 3 and (
                    failures >= entry.success_count + 2)
                else entry.review_state
            )
            return self._replace_entry(replace(
                entry,
                use_count=entry.use_count + 1,
                success_count=entry.success_count + (1 if success else 0),
                failure_count=failures,
                last_outcome="success" if success else "failure",
                last_verified_at=now if success else entry.last_verified_at,
                last_used_at=now,
                review_state=review_state,
            ))
        return None

    def deletion_plan(
        self,
        entry_id: str,
        *,
        mode: AssetDeletionMode | str = AssetDeletionMode.QUARANTINE,
    ) -> AssetDeletionPlan:
        assets = [
            entry.asset
            for scope in MEMORY_SCOPE_ORDER
            for entry in self._load_scope(scope)
            if entry.asset is not None
        ]
        return AssetDependencyGraph(assets).plan_delete(
            str(entry_id or "").strip(), mode=mode)

    def forget(
        self,
        entry_id: str,
        *,
        scope: Optional[MemoryScope | str] = None,
        expected_revision: Optional[int] = None,
        mode: AssetDeletionMode | str = AssetDeletionMode.HARD_DELETE,
        reason: str = "",
        policy_version: str = "",
        dry_run: bool = False,
        scrub_residuals: Optional[bool] = None,
    ) -> MemoryDeletionReport:
        target = str(entry_id or "").strip()
        normalized_mode = AssetDeletionMode(mode)
        plan = self.deletion_plan(target, mode=normalized_mode)
        scrub = bool(
            getattr(self, "scrub_residuals_on_delete", False)
            if scrub_residuals is None else scrub_residuals
        )
        deletion_id = f"memdel-{uuid.uuid4().hex[:16]}"
        quarantined: list[str] = []
        removed_ids: list[str] = []
        removed_entries: list[MemoryEntry] = []
        removed: MemoryEntry | None = None
        if dry_run:
            planned_entries = [
                entry for affected_id in plan.affected_asset_ids
                for entry in (self._find_entry(affected_id, scope)[0],)
                if entry is not None
            ]
            purge = (
                purge_memory_artifacts(
                    self, planned_entries, reason=reason,
                    dry_run=True, scrub_residuals=scrub)
                if normalized_mode is not AssetDeletionMode.QUARANTINE
                and planned_entries else {}
            )
            manifest: dict[str, object] = {
                "deletion_id": deletion_id,
                "target_entry_id": target,
                "mode": normalized_mode.value,
                "status": "planned",
                "reason": reason,
                "policy_version": policy_version,
                "affected_ids": list(plan.affected_asset_ids),
                "planned_removed_ids": list(plan.affected_asset_ids),
                "quarantined_ids": [],
                "removed_ids": [],
                "tombstone_ids": [],
                "scrub_residuals": scrub,
                "purge": purge,
                "residual_scan": (
                    purge.get("residual_scan", {})
                    if isinstance(purge, Mapping) else {}),
                "residual_stores": [
                    "session_history",
                    "context_checkpoints",
                    "workspace_snapshots",
                ],
            }
            return MemoryDeletionReport(
                entry_id=target,
                removed=None,
                plan=replace(plan, evidence={
                    **dict(plan.evidence), "deletion": manifest}),
                index_refreshed=False,
                removed_ids=(),
                quarantined_ids=(),
                tombstone_ids=(),
            )
        if normalized_mode is AssetDeletionMode.QUARANTINE:
            for affected_id in plan.affected_asset_ids:
                entry, entry_scope = self._find_entry(affected_id, scope)
                if entry is None:
                    continue
                asset = (
                    entry.asset.with_status(
                        AssetStatus.QUARANTINED,
                        reason="memory forget quarantine",
                    )
                    if entry.asset is not None else None
                )
                self._replace_entry(
                    replace(
                        entry,
                        asset=asset,
                        review_state=MemoryReviewState.QUARANTINED,
                        lifecycle_status=StateObjectStatus.QUARANTINED,
                    ),
                    expected_revision=(
                        expected_revision
                        if affected_id == target else None),
                )
                quarantined.append(affected_id)
        else:
            removed = self.remove(
                target,
                scope=scope,
                expected_revision=expected_revision,
                reason=reason,
                policy_version=policy_version,
            )
            if removed is not None:
                removed_ids.append(removed.id)
                removed_entries.append(removed)
            for affected_id in plan.affected_asset_ids:
                if affected_id == target:
                    continue
                derived = self.remove(
                    affected_id,
                    reason=reason,
                    policy_version=policy_version,
                )
                if derived is not None:
                    removed_ids.append(derived.id)
                    removed_entries.append(derived)
        registry = getattr(self, "tombstone_registry", None)
        tombstone_ids = (
            tuple(
                item.tombstone_id
                for item in registry.records()
                if item.memory_id in set(removed_ids)
            )
            if registry is not None else ()
        )
        purge = (
            purge_memory_artifacts(
                self, removed_entries, reason=reason,
                scrub_residuals=scrub)
            if normalized_mode is not AssetDeletionMode.QUARANTINE
            and removed_entries else {}
        )
        raw_errors = (
            purge.get("errors")
            if isinstance(purge, Mapping) else ()
        )
        errors = (
            [str(item) for item in raw_errors]
            if isinstance(raw_errors, (list, tuple)) else []
        )
        raw_residual = (
            purge.get("residual_stores")
            if isinstance(purge, Mapping) else None
        )
        residual_stores = (
            [str(item) for item in raw_residual]
            if isinstance(raw_residual, (list, tuple)) else [
                "session_history", "context_checkpoints",
                "workspace_snapshots",
            ]
        )
        status = "not_found"
        if removed_ids or quarantined:
            status = "partial" if errors else "completed"
        manifest = {
            "deletion_id": deletion_id,
            "target_entry_id": target,
            "mode": normalized_mode.value,
            "status": status,
            "reason": reason,
            "policy_version": policy_version,
            "affected_ids": list(plan.affected_asset_ids),
            "removed_ids": list(removed_ids),
            "quarantined_ids": list(quarantined),
            "tombstone_ids": list(tombstone_ids),
            "scrub_residuals": scrub,
            "purge": purge,
            "residual_scan": (
                purge.get("residual_scan", {})
                if isinstance(purge, Mapping) else {}),
            "residual_stores": residual_stores,
            "index_refreshed": bool(removed_ids or quarantined),
        }
        return MemoryDeletionReport(
            entry_id=target,
            removed=removed,
            plan=replace(plan, evidence={
                **dict(plan.evidence), "deletion": manifest}),
            index_refreshed=bool(removed_ids or quarantined),
            removed_ids=tuple(removed_ids),
            quarantined_ids=tuple(quarantined),
            tombstone_ids=tombstone_ids,
        )

    def _find_entry(
        self,
        entry_id: str,
        scope: Optional[MemoryScope | str],
    ) -> tuple[MemoryEntry | None, MemoryScope | None]:
        selected = (
            (coerce_memory_scope(scope),)
            if scope is not None else MEMORY_SCOPE_ORDER)
        for current_scope in selected:
            entry = next(
                (item for item in self._load_scope(current_scope)
                 if item.id == entry_id),
                None,
            )
            if entry is not None:
                return entry, current_scope
        return None, None

    def remove(
        self,
        entry_id: str,
        *,
        scope: Optional[MemoryScope | str] = None,
        expected_revision: Optional[int] = None,
        tombstone_mode: DeletionMode | str = DeletionMode.TOMBSTONE,
        reason: str = "",
        policy_version: str = "",
        derived_ids: tuple[str, ...] = (),
    ) -> Optional[MemoryEntry]:
        """Remove one entry and refresh its derived Markdown views."""
        started = time.perf_counter()
        target = str(entry_id).strip()
        if not target:
            return None
        selected = (
            (coerce_memory_scope(scope),)
            if scope is not None else MEMORY_SCOPE_ORDER)
        if expected_revision is not None and len(selected) != 1:
            raise ValueError("expected_revision 要求显式指定 scope")
        with self._lock, ExitStack() as stack:
            for selected_scope in selected:
                stack.enter_context(self._scope_lock(selected_scope))
            for current_scope in selected:
                self._assert_revision(current_scope, expected_revision)
                entries = self._load_scope(
                    current_scope, include_tombstoned=True)
                removed = next(
                    (entry for entry in entries if entry.id == target), None)
                if removed is None:
                    continue
                registry = getattr(self, "tombstone_registry", None)
                if registry is None:
                    raise RuntimeError(
                        "Memory Tombstone Registry 不可用，删除已拒绝")
                registry.register_entry(
                    removed,
                    mode=tombstone_mode,
                    reason=reason,
                    policy_version=policy_version,
                    derived_ids=derived_ids,
                )
                path = self.scope_path(current_scope)
                if path is None:
                    self._session_entries = [
                        entry for entry in entries
                        if entry.id != target
                        and not self._is_tombstoned(entry)]
                else:
                    self._write_scope(path, (
                        entry for entry in entries
                        if entry.id != target
                        and not self._is_tombstoned(entry)))
                index = getattr(self, "metadata_index", None)
                delete_index = getattr(index, "delete", None)
                if callable(delete_index):
                    try:
                        delete_index(target)
                    except Exception:
                        pass
                self._set_revision(
                    current_scope, self.revision(current_scope) + 1)
                try:
                    self.refresh_markdown_views()
                except OSError:
                    pass
                latency = getattr(self, "_record_mutation_latency", None)
                if callable(latency):
                    latency(removed.id, started)
                return removed
        return None

    def apply_lifecycle(
        self,
        entry_id: str,
        *,
        mode: DeletionMode | str,
        reason: str = "",
        policy_version: str = "",
    ) -> Optional[MemoryEntry]:
        """Apply one lifecycle mode to a memory without silently purging it."""
        normalized = DeletionMode(mode)
        if normalized in {
            DeletionMode.TOMBSTONE,
            DeletionMode.PURGE,
        }:
            self.remove(
                entry_id,
                tombstone_mode=DeletionMode.TOMBSTONE,
                reason=reason,
                policy_version=policy_version,
            )
            return None
        entry, _scope = self._find_entry(entry_id, None)
        if entry is None:
            return None
        status = {
            DeletionMode.DECAY: StateObjectStatus.STALE,
            DeletionMode.ARCHIVE: StateObjectStatus.ARCHIVED,
            DeletionMode.SUPERSEDE: StateObjectStatus.SUPERSEDED,
            DeletionMode.BLOCK_READS: StateObjectStatus.READ_BLOCKED,
            DeletionMode.QUARANTINE: StateObjectStatus.QUARANTINED,
            DeletionMode.LEGAL_HOLD: StateObjectStatus.LEGAL_HOLD,
        }[normalized]
        asset = entry.asset
        if normalized is DeletionMode.QUARANTINE and asset is not None:
            asset = asset.with_status(
                AssetStatus.QUARANTINED,
                reason=reason or "memory lifecycle quarantine",
            )
        return self._replace_entry(replace(
            entry,
            lifecycle_status=status,
            asset=asset,
            review_state=(
                MemoryReviewState.QUARANTINED
                if normalized is DeletionMode.QUARANTINE
                else entry.review_state
            ),
        ))

    def restore(
        self,
        entry_id: str,
        *,
        scope: Optional[MemoryScope | str] = None,
        expected_revision: Optional[int] = None,
    ) -> Optional[MemoryEntry]:
        """Restore a non-deleted memory to active readability."""
        entry, _scope = self._find_entry(entry_id, scope)
        if entry is None:
            return None
        asset = entry.asset
        if asset is not None and asset.status is not AssetStatus.ACTIVE:
            asset = asset.with_status(
                AssetStatus.ACTIVE, reason="memory restored")
        return self._replace_entry(replace(
            entry,
            lifecycle_status=StateObjectStatus.ACTIVE,
            review_state=MemoryReviewState.ACTIVE,
            asset=asset,
        ), expected_revision=expected_revision)


__all__ = [
    "MemoryLifecycleAction",
    "MemoryLifecycleDecision",
    "MemoryLifecyclePolicy",
    "MemoryLifecycleReapResult",
    "MemoryLifecycleReaper",
    "MemoryStoreLifecycleMixin",
]
