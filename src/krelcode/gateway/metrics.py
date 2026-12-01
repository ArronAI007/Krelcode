"""Gateway stream metrics sinks."""

from __future__ import annotations

from typing import Mapping

from ..contracts.gateway import GatewayMetricsPort, GatewayStreamMetrics


class NullGatewayMetrics(GatewayMetricsPort):
    def record_stream(self, metrics: GatewayStreamMetrics) -> None:
        return None


class InMemoryGatewayMetrics(GatewayMetricsPort):
    def __init__(self, limit: int = 10_000) -> None:
        self.limit = max(1, int(limit))
        self.records: list[GatewayStreamMetrics] = []

    def record_stream(self, metrics: GatewayStreamMetrics) -> None:
        self.records.append(metrics)
        if len(self.records) > self.limit:
            del self.records[:len(self.records) - self.limit]

    def summary(self) -> Mapping[str, object]:
        completed = [
            item for item in self.records
            if item.outcome == "completed"
        ]
        ttfts = [
            item.ttft_ms for item in completed
            if item.ttft_ms is not None
        ]
        return {
            "requests": len(self.records),
            "completed": len(completed),
            "errors": sum(
                1 for item in self.records if item.outcome != "completed"),
            "average_ttft_ms": (
                round(sum(ttfts) / len(ttfts), 3) if ttfts else None),
            "max_stream_idle_ms": max(
                (item.max_stream_idle_ms for item in self.records),
                default=0.0,
            ),
            "fallbacks": sum(
                item.fallback_count for item in self.records),
        }


__all__ = ["InMemoryGatewayMetrics", "NullGatewayMetrics"]
