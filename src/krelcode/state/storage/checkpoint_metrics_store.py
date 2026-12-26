"""Durable checkpoint metrics for cost-aware policy decisions."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from krelcode.contracts.checkpoint import CheckpointMetrics, CheckpointMetricsSummary
from krelcode.core.durable_files import fsync_directory


class CheckpointMetricsStoreError(RuntimeError):
    pass


class LocalCheckpointMetricsStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._metrics: list[CheckpointMetrics] = []
        self._load()

    def record(self, metrics: CheckpointMetrics) -> CheckpointMetrics:
        with self._lock:
            self._metrics.append(metrics)
            self._append(metrics)
            return metrics

    def list_for_task(
        self,
        task_id: str,
        *,
        limit: int = 100,
    ) -> tuple[CheckpointMetrics, ...]:
        with self._lock:
            latest_by_bundle: dict[str, CheckpointMetrics] = {}
            for item in self._metrics:
                if item.task_id != str(task_id or ""):
                    continue
                latest_by_bundle[item.bundle_id or item.checkpoint_id] = item
            values = list(latest_by_bundle.values())
            values.sort(key=lambda item: item.created_at, reverse=True)
            return tuple(values[:max(1, int(limit))])

    def summary(self, task_id: str) -> CheckpointMetricsSummary:
        values = self.list_for_task(task_id, limit=1_000_000)
        count = len(values)
        if count <= 0:
            return CheckpointMetricsSummary(task_id=str(task_id or ""))
        return CheckpointMetricsSummary(
            task_id=str(task_id or ""),
            sample_count=count,
            average_size_bytes=sum(
                item.size_bytes for item in values) / count,
            average_write_duration_ms=sum(
                item.write_duration_ms for item in values) / count,
            average_restore_duration_ms=sum(
                item.restore_duration_ms for item in values if (
                    item.restore_duration_ms > 0)) / max(
                        1,
                        sum(
                            1 for item in values
                            if item.restore_duration_ms > 0
                        ),
                    ),
            max_lag_events=max(
                (item.lag_events for item in values), default=0),
            max_lag_seconds=max(
                (item.lag_seconds for item in values), default=0.0),
            objective_breach_count=sum(
                1 for item in values if not item.objective_passed),
        )

    def record_restore(
        self,
        bundle_id: str,
        duration_ms: float,
    ) -> CheckpointMetrics | None:
        with self._lock:
            for index in range(len(self._metrics) - 1, -1, -1):
                item = self._metrics[index]
                if item.bundle_id != str(bundle_id or ""):
                    continue
                updated = replace(
                    item,
                    restore_duration_ms=max(0.0, float(duration_ms)),
                )
                self._metrics[index] = updated
                self._append(updated)
                return updated
            return None

    def _load(self) -> None:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            raise CheckpointMetricsStoreError(
                f"Checkpoint Metrics 读取失败: {exc}") from exc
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
            try:
                self._metrics.append(CheckpointMetrics.from_mapping(item))
            except (TypeError, ValueError):
                continue

    def _append(self, metrics: CheckpointMetrics) -> None:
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
    "CheckpointMetricsStoreError",
    "LocalCheckpointMetricsStore",
]
