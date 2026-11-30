"""Append-only metrics for Workspace fencing and publication decisions."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Mapping

from ..contracts.workspace_control import (
    WorkspaceFencingEvent,
    WorkspaceFencingEventType,
    WorkspaceFencingMetrics,
)
from ..core.durable_files import fsync_directory


class WorkspaceFencingMetricsStoreError(RuntimeError):
    pass


class LocalWorkspaceFencingMetricsStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._events: list[WorkspaceFencingEvent] = []
        self._load()

    def record(
        self,
        event: WorkspaceFencingEvent,
    ) -> WorkspaceFencingEvent:
        with self._lock:
            self._events.append(event)
            self._append(event)
            return event

    def count(
        self,
        event_type: WorkspaceFencingEventType | str,
        **context: str,
    ) -> int:
        with self._lock:
            return sum(
                item.count
                for item in self._events
                if item.event_type is WorkspaceFencingEventType(event_type)
                and _matches(item, context)
            )

    def list_events(
        self,
        *,
        task_id: str = "",
        workspace_id: str = "",
        limit: int = 100,
    ) -> tuple[WorkspaceFencingEvent, ...]:
        with self._lock:
            values = [
                item for item in self._events
                if (
                    not task_id
                    or item.task_id == str(task_id or "")
                )
                and (
                    not workspace_id
                    or item.workspace_id == str(workspace_id or "")
                )
            ]
            values.sort(key=lambda item: item.created_at, reverse=True)
            return tuple(values[:max(1, int(limit))])

    def summary(
        self,
        *,
        task_id: str = "",
        workspace_id: str = "",
    ) -> WorkspaceFencingMetrics:
        events = self.list_events(
            task_id=task_id,
            workspace_id=workspace_id,
            limit=1_000_000,
        )
        counts: dict[str, int] = {}
        for item in events:
            key = WorkspaceFencingEventType(item.event_type).value
            counts[key] = counts.get(key, 0) + item.count
        return WorkspaceFencingMetrics(
            task_id=task_id,
            workspace_id=workspace_id,
            total_events=sum(counts.values()),
            counts=counts,
            latest_at=max(
                (item.created_at for item in events), default=0.0),
        )

    def _load(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            raise WorkspaceFencingMetricsStoreError(
                f"Workspace Fencing Metrics 读取失败: {exc}") from exc
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, Mapping):
                continue
            try:
                self._events.append(
                    WorkspaceFencingEvent.from_mapping(raw))
            except (TypeError, ValueError):
                continue

    def _append(self, event: WorkspaceFencingEvent) -> None:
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


def _matches(
    event: WorkspaceFencingEvent,
    context: Mapping[str, str],
) -> bool:
    for key, expected in context.items():
        if not expected:
            continue
        if str(getattr(event, key, "")) != str(expected):
            return False
    return True


__all__ = [
    "LocalWorkspaceFencingMetricsStore",
    "WorkspaceFencingMetricsStoreError",
]
