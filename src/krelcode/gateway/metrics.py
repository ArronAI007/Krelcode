"""Gateway stream metrics sinks."""

from __future__ import annotations

from typing import Mapping

from ..contracts.gateway import (
    GatewayAttemptMetrics,
    GatewayMetricsPort,
    GatewayRecoveryEvent,
    GatewayStreamMetrics,
)
from ..contracts.gateway_analytics import GatewayRoutingAnalytics
from ..contracts.outcome import BusinessOutcome
from .routing_metrics import build_routing_analytics


class NullGatewayMetrics(GatewayMetricsPort):
    def record_stream(self, metrics: GatewayStreamMetrics) -> None:
        return None

    def record_attempt(self, metrics: GatewayAttemptMetrics) -> None:
        return None

    def record_recovery(self, event: GatewayRecoveryEvent) -> None:
        return None

    def record_outcome(self, outcome: BusinessOutcome) -> None:
        return None


class InMemoryGatewayMetrics(GatewayMetricsPort):
    def __init__(self, limit: int = 10_000) -> None:
        self.limit = max(1, int(limit))
        self.records: list[GatewayStreamMetrics] = []
        self.attempts: list[GatewayAttemptMetrics] = []
        self.recovery_events: list[GatewayRecoveryEvent] = []
        self.outcomes: list[BusinessOutcome] = []

    def record_stream(self, metrics: GatewayStreamMetrics) -> None:
        self.records.append(metrics)
        if len(self.records) > self.limit:
            del self.records[:len(self.records) - self.limit]

    def record_attempt(self, metrics: GatewayAttemptMetrics) -> None:
        self.attempts.append(metrics)
        if len(self.attempts) > self.limit:
            del self.attempts[:len(self.attempts) - self.limit]

    def record_recovery(self, event: GatewayRecoveryEvent) -> None:
        self.recovery_events.append(event)
        if len(self.recovery_events) > self.limit:
            del self.recovery_events[
                :len(self.recovery_events) - self.limit]

    def record_outcome(self, outcome: BusinessOutcome) -> None:
        self.outcomes = [
            item for item in self.outcomes
            if item.outcome_id != outcome.outcome_id
        ]
        self.outcomes.append(outcome)
        if len(self.outcomes) > self.limit:
            del self.outcomes[:len(self.outcomes) - self.limit]

    def routing_analytics(self) -> GatewayRoutingAnalytics:
        return build_routing_analytics(
            self.attempts,
            self.records,
            self.outcomes,
        )

    def summary(self) -> Mapping[str, object]:
        routing = self.routing_analytics()
        completed = [
            item for item in self.records
            if item.outcome == "completed"
        ]
        ttfts = [
            item.ttft_ms for item in completed
            if item.ttft_ms is not None
        ]
        attempt_ttfts = [
            item.ttft_ms for item in self.attempts
            if item.outcome == "completed" and item.ttft_ms is not None
        ]
        by_provider: dict[str, dict[str, int | float | None]] = {}
        for item in self.attempts:
            provider = by_provider.setdefault(
                item.provider,
                {
                    "attempts": 0,
                    "errors": 0,
                    "average_ttft_ms": None,
                    "_ttft_total": 0.0,
                    "_ttft_count": 0,
                },
            )
            provider["attempts"] = int(provider["attempts"] or 0) + 1
            if item.outcome != "completed":
                provider["errors"] = int(provider["errors"] or 0) + 1
            if item.ttft_ms is not None:
                provider["_ttft_total"] = (
                    float(provider["_ttft_total"] or 0.0)
                    + item.ttft_ms
                )
                provider["_ttft_count"] = (
                    int(provider["_ttft_count"] or 0) + 1
                )
        for provider in by_provider.values():
            count = int(provider.pop("_ttft_count") or 0)
            total = float(provider.pop("_ttft_total") or 0.0)
            provider["average_ttft_ms"] = (
                round(total / count, 3) if count else None)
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
            "attempts": len(self.attempts),
            "attempt_errors": sum(
                1 for item in self.attempts if item.outcome != "completed"),
            "attempt_average_ttft_ms": (
                round(sum(attempt_ttfts) / len(attempt_ttfts), 3)
                if attempt_ttfts else None
            ),
            "usage_unknown": sum(
                1 for item in self.attempts
                if item.usage_source != "provider"),
            "settlement_errors": sum(
                1 for item in self.attempts
                if item.settlement_status == "settlement_error"),
            "retry_decisions": sum(
                1 for item in self.recovery_events
                if str(getattr(item.kind, "value", item.kind))
                == "retry_scheduled"),
            "fallback_decisions": sum(
                1 for item in self.recovery_events
                if str(getattr(item.kind, "value", item.kind))
                == "fallback_selected"),
            "health_removals": sum(
                1 for item in self.recovery_events
                if str(getattr(item.kind, "value", item.kind))
                == "health_removed"),
            "budget_overages": sum(
                1 for item in self.recovery_events
                if str(getattr(item.kind, "value", item.kind))
                == "budget_overage"),
            "unknown_holds": sum(
                1 for item in self.recovery_events
                if str(getattr(item.kind, "value", item.kind))
                == "unknown_hold_retained"),
            "cost_per_accepted_task_usd": (
                routing.cost_per_accepted_task_usd),
            "model_switch_rate": routing.model_switch_rate,
            "attempt_route_switch_rate": (
                routing.attempt_route_switch_rate),
            "fallback_request_success_rate": (
                routing.fallback_request_success_rate),
            "fallback_task_acceptance_rate": (
                routing.fallback_task_acceptance_rate),
            "task_rework_rate": routing.task_rework_rate,
            "cache_economics": {
                item.effective_mode: item.to_dict()
                for item in routing.cache_modes
            },
            "routing_stability": routing.to_dict(),
            "by_provider": by_provider,
        }


__all__ = ["InMemoryGatewayMetrics", "NullGatewayMetrics"]
