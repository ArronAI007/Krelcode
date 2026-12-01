"""Append-only metrics for storage migration, restore, cache and cost."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from ..contracts.storage_lifecycle import (
    StorageLifecycleEvent,
    StorageLifecycleEventType,
    StorageLifecycleMetrics,
)
from ..core.durable_files import fsync_directory


class StorageLifecycleMetricsStoreError(RuntimeError):
    pass


class LocalStorageLifecycleMetricsStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._events: list[StorageLifecycleEvent] = []
        self._load()

    def record(
        self,
        event: StorageLifecycleEvent,
    ) -> StorageLifecycleEvent:
        with self._lock:
            self._events.append(event)
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    event.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            fsync_directory(self.path.parent)
            return event

    def summary(self, *, tenant_id: str = "") -> StorageLifecycleMetrics:
        with self._lock:
            events = [
                item for item in self._events
                if not tenant_id or item.tenant_id == tenant_id
            ]
        counts: dict[str, int] = {}
        for event in events:
            key = StorageLifecycleEventType(event.event_type).value
            counts[key] = counts.get(key, 0) + event.count
        return StorageLifecycleMetrics(
            tenant_id=tenant_id,
            event_counts=counts,
            bytes_archived=sum(
                item.size_bytes for item in events
                if item.event_type is StorageLifecycleEventType.ARCHIVED),
            bytes_restored=sum(
                item.size_bytes for item in events
                if item.event_type is StorageLifecycleEventType.RESTORED),
            migration_duration_ms=sum(
                item.duration_ms for item in events
                if item.event_type in {
                    StorageLifecycleEventType.ARCHIVED,
                    StorageLifecycleEventType.MIGRATION_VERIFIED,
                    StorageLifecycleEventType.MIGRATION_FAILED,
                }),
            restore_duration_ms=sum(
                item.duration_ms for item in events
                if item.event_type is StorageLifecycleEventType.RESTORED),
            estimated_cost=sum(item.cost for item in events),
            archive_hits=sum(
                item.count for item in events
                if item.event_type is StorageLifecycleEventType.ARCHIVE_HIT),
            archive_misses=sum(
                item.count for item in events
                if item.event_type is StorageLifecycleEventType.ARCHIVE_MISS),
            contaminations=sum(
                item.count for item in events
                if item.event_type is StorageLifecycleEventType.CONTAMINATION),
        )

    def events(self) -> tuple[StorageLifecycleEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def _load(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            raise StorageLifecycleMetricsStoreError(
                f"Storage Lifecycle Metrics 读取失败: {exc}") from exc
        for line in text.splitlines():
            try:
                raw = json.loads(line)
                self._events.append(StorageLifecycleEvent.from_mapping(raw))
            except (
                json.JSONDecodeError, TypeError, ValueError,
            ):
                continue


__all__ = [
    "LocalStorageLifecycleMetricsStore",
    "StorageLifecycleMetricsStoreError",
]
