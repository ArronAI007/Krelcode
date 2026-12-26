"""Local metric exporter used for tests and embedded diagnostics."""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import Iterable, Mapping

from ..contracts.observability_metrics import (
    METRIC_DEFINITIONS,
    MetricExporterPort,
    MetricKind,
    MetricObservation,
)

METRIC_KINDS = {
    name: definition.kind.value
    for name, definition in METRIC_DEFINITIONS.items()
}


class InMemoryMetricExporter:
    def __init__(self, limit: int = 20_000) -> None:
        self.limit = max(1, int(limit))
        self._lock = threading.RLock()
        self.observations: list[MetricObservation] = []
        self.counters: dict[
            tuple[str, tuple[tuple[str, str], ...]], float
        ] = defaultdict(float)

    def export(self, observation: MetricObservation) -> None:
        key = (
            observation.name,
            tuple(sorted(dict(observation.labels).items())),
        )
        with self._lock:
            self.observations.append(observation)
            if len(self.observations) > self.limit:
                del self.observations[:len(self.observations) - self.limit]
            if MetricKind(METRIC_KINDS[observation.name]) is MetricKind.COUNTER:
                self.counters[key] += observation.value

    def counter_value(
        self,
        name: str,
        labels: Mapping[str, str] | None = None,
    ) -> float:
        key = (
            str(name),
            tuple(sorted(dict(labels or {}).items())),
        )
        with self._lock:
            return float(self.counters.get(key, 0.0))

    def histogram_values(
        self,
        name: str,
    ) -> tuple[float, ...]:
        with self._lock:
            return tuple(
                item.value for item in self.observations
                if (
                    item.name == name
                    and METRIC_KINDS[item.name] == MetricKind.HISTOGRAM.value
                )
            )

class CompositeMetricExporter:
    """Fan out validated observations to multiple exporters in order."""

    def __init__(self, exporters: Iterable[MetricExporterPort]) -> None:
        self.exporters = tuple(exporters)

    def export(self, observation: MetricObservation) -> None:
        for exporter in self.exporters:
            exporter.export(observation)


__all__ = ["CompositeMetricExporter", "InMemoryMetricExporter"]
