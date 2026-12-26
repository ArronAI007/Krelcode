"""Durable takeover and recovery metrics."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Mapping

from krelcode.contracts.durable_execution import DurableExecutionMetrics
from krelcode.core.durable_files import fsync_directory


class DurableExecutionMetricsStoreError(RuntimeError):
    pass


class LocalDurableExecutionMetricsStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._metrics: list[DurableExecutionMetrics] = []
        self._load()

    def record(
        self,
        metrics: DurableExecutionMetrics,
    ) -> DurableExecutionMetrics:
        with self._lock:
            self._metrics.append(metrics)
            self._append(metrics)
            return metrics

    def list_for_task(
        self,
        task_id: str,
        *,
        limit: int = 100,
    ) -> tuple[DurableExecutionMetrics, ...]:
        with self._lock:
            values = [
                item for item in self._metrics
                if item.task_id == str(task_id or "")
            ]
            values.sort(key=lambda item: item.created_at, reverse=True)
            return tuple(values[:max(1, int(limit))])

    def aggregate(self, task_id: str) -> dict[str, object]:
        values = self.list_for_task(task_id, limit=1_000_000)
        return {
            "task_id": str(task_id or ""),
            "takeover_attempts": sum(
                1 for item in values if item.takeover_attempted),
            "takeover_successes": sum(
                1 for item in values if item.takeover_succeeded),
            "takeover_duration_ms": sum(
                item.takeover_duration_ms for item in values),
            "stale_fence_rejections": sum(
                item.stale_fence_rejections for item in values),
            "lease_expirations": sum(
                item.lease_expirations for item in values),
            "replayed_event_count": sum(
                item.replayed_event_count for item in values),
            "recovery_bundle_fallbacks": sum(
                item.recovery_bundle_fallbacks for item in values),
            "recovery_probe_failures": sum(
                item.recovery_probe_failures for item in values),
            "unknown_side_effect_blocks": sum(
                item.unknown_side_effect_blocks for item in values),
            "state_cas_conflicts": sum(
                item.state_cas_conflicts for item in values),
        }

    def _load(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            raise DurableExecutionMetricsStoreError(
                f"Durable Execution Metrics 读取失败: {exc}") from exc
        items: list[object] = []
        try:
            raw = json.loads(text)
            if isinstance(raw, Mapping) and isinstance(
                raw.get("metrics"), list
            ):
                items = list(raw["metrics"])
        except json.JSONDecodeError:
            for line in text.splitlines():
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, Mapping):
                    items.append(item)
        for item in items:
            if not isinstance(item, Mapping):
                continue
            metadata = item.get("metadata")
            try:
                self._metrics.append(DurableExecutionMetrics(
                    task_id=str(item.get("task_id") or ""),
                    takeover_attempted=bool(
                        item.get("takeover_attempted", False)),
                    takeover_succeeded=bool(
                        item.get("takeover_succeeded", False)),
                    takeover_duration_ms=float(str(
                        item.get("takeover_duration_ms") or 0.0)),
                    stale_fence_rejections=int(str(
                        item.get("stale_fence_rejections") or 0)),
                    lease_expirations=int(str(
                        item.get("lease_expirations") or 0)),
                    replayed_event_count=int(str(
                        item.get("replayed_event_count") or 0)),
                    recovery_bundle_fallbacks=int(str(
                        item.get("recovery_bundle_fallbacks") or 0)),
                    recovery_probe_failures=int(str(
                        item.get("recovery_probe_failures") or 0)),
                    unknown_side_effect_blocks=int(str(
                        item.get("unknown_side_effect_blocks") or 0)),
                    state_cas_conflicts=int(str(
                        item.get("state_cas_conflicts") or 0)),
                    created_at=float(str(
                        item.get("created_at") or 0.0)),
                    metadata=(
                        dict(metadata)
                        if isinstance(metadata, Mapping) else {}
                    ),
                ))
            except (TypeError, ValueError):
                continue

    def _append(self, metrics: DurableExecutionMetrics) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(
                metrics.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        fsync_directory(self.path.parent)


__all__ = [
    "DurableExecutionMetricsStoreError",
    "LocalDurableExecutionMetricsStore",
]
