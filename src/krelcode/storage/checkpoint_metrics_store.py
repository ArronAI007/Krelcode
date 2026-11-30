"""Durable checkpoint metrics for cost-aware policy decisions."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from ..contracts.checkpoint import CheckpointMetrics, CheckpointMetricsSummary
from ..core.durable_files import atomic_write_text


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
            self._save()
            return metrics

    def list_for_task(
        self,
        task_id: str,
        *,
        limit: int = 100,
    ) -> tuple[CheckpointMetrics, ...]:
        with self._lock:
            values = [
                item for item in self._metrics
                if item.task_id == str(task_id or "")
            ]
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
                self._save()
                return updated
            return None

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise CheckpointMetricsStoreError(
                f"Checkpoint Metrics 读取失败: {exc}") from exc
        items = raw.get("metrics") if isinstance(raw, Mapping) else None
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            try:
                self._metrics.append(CheckpointMetrics.from_mapping(item))
            except (TypeError, ValueError):
                continue

    def _save(self) -> None:
        atomic_write_text(self.path, json.dumps({
            "version": 1,
            "metrics": [
                item.to_dict()
                for item in self._metrics[-10_000:]
            ],
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n")


__all__ = [
    "CheckpointMetricsStoreError",
    "LocalCheckpointMetricsStore",
]
