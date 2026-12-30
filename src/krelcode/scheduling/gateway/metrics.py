"""Gateway stream metrics sinks."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Mapping

from krelcode.contracts.cost_governance import CostDimensions
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics, GatewayStreamMetrics
from krelcode.contracts.gateway_reliability import GatewayRecoveryEvent
from krelcode.contracts.gateway_ports import GatewayMetricsPort
from krelcode.contracts.gateway_analytics import GatewayRoutingAnalytics
from krelcode.contracts.gateway_diagnostics import GatewayDecisionObservation, GatewayDeploymentProfile, GatewayInfrastructureObservation, MCPCallObservation
from krelcode.contracts.gateway_routing_policy import StepRoutingOutcome
from krelcode.contracts.observability_metrics import DEFAULT_LATENCY_BUCKETS_MS, HistogramSnapshot, MetricExporterPort
from krelcode.contracts.outcome import BusinessOutcome
from .metric_export import GatewayMetricTelemetry, route_id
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

    def record_step_outcome(self, outcome: StepRoutingOutcome) -> None:
        return None

    def record_decision(self, observation: GatewayDecisionObservation) -> None:
        return None

    def record_mcp_call(self, observation: MCPCallObservation) -> None:
        return None

    def record_infrastructure(
        self,
        observation: GatewayInfrastructureObservation,
    ) -> None:
        return None


class InMemoryGatewayMetrics(GatewayMetricsPort):
    def __init__(
        self,
        limit: int = 10_000,
        *,
        cost_ledger: object | None = None,
        metric_exporter: MetricExporterPort | None = None,
        latency_buckets_ms: tuple[float, ...] | None = None,
        deployment: GatewayDeploymentProfile | None = None,
    ) -> None:
        self.limit = max(1, int(limit))
        self.records: list[GatewayStreamMetrics] = []
        self.attempts: list[GatewayAttemptMetrics] = []
        self.recovery_events: list[GatewayRecoveryEvent] = []
        self.outcomes: list[BusinessOutcome] = []
        self.step_outcomes: list[StepRoutingOutcome] = []
        self.decisions: list[GatewayDecisionObservation] = []
        self.mcp_calls: list[MCPCallObservation] = []
        self.infrastructure: list[GatewayInfrastructureObservation] = []
        self.cost_ledger = cost_ledger
        self.telemetry = GatewayMetricTelemetry(
            metric_exporter,
            latency_buckets_ms=(
                latency_buckets_ms or DEFAULT_LATENCY_BUCKETS_MS),
            deployment=deployment,
        )

    def record_stream(self, metrics: GatewayStreamMetrics) -> None:
        self.records.append(metrics)
        self.telemetry.record_stream(metrics)
        if len(self.records) > self.limit:
            del self.records[:len(self.records) - self.limit]

    def record_attempt(self, metrics: GatewayAttemptMetrics) -> None:
        attempt_key = metrics.attempt_id or metrics.call_id
        if attempt_key and any(
            (item.attempt_id or item.call_id) == attempt_key
            for item in self.attempts
        ):
            return
        self.attempts.append(metrics)
        self.telemetry.record_attempt(metrics)
        if len(self.attempts) > self.limit:
            del self.attempts[:len(self.attempts) - self.limit]
        record_model = getattr(
            self.cost_ledger, "record_model_usage", None)
        if not callable(record_model):
            return
        correlation = metrics.correlation
        usage_known = _attempt_usage_known(metrics)
        record_model(
            tokens=metrics.input_tokens + metrics.output_tokens,
            amount_usd=metrics.actual_cost_usd if usage_known else 0.0,
            dimensions=CostDimensions(
                principal_id=correlation.principal_id,
                project_id=correlation.project_id,
                workspace_id=correlation.workspace_id,
                agent_id=correlation.agent_id,
                workload_id=correlation.workload_id,
                task_id=correlation.task_id,
                business_task_id=correlation.task_id,
                runtime_execution_id=correlation.execution_id,
                attribution_status=(
                    "attributed"
                    if correlation.task_id else "unattributed"
                ),
            ),
            source_system="gateway-attempt",
            object_id=correlation.task_id or correlation.execution_id,
            entry_id=f"model-attempt-{attempt_key}",
            attempt_id=metrics.attempt_id,
            call_id=metrics.call_id or correlation.call_id,
            usage_known=usage_known,
            metadata={
                "ledger_role": "primary_model_cost",
                "provider": metrics.provider,
                "model": metrics.model,
                "adapter_version": metrics.adapter_version,
                "usage_source": metrics.usage_source,
                "settlement_status": metrics.settlement_status,
                "price_version": metrics.price_version,
                "business_task_id": correlation.task_id,
                "runtime_execution_id": correlation.execution_id,
                "routing_plan_id": metrics.routing_plan_id,
                "routing_plan_version": metrics.routing_plan_version,
                "route_tier": metrics.route_tier,
                "route_decision_id": metrics.route_decision_id,
                "route_epoch_id": metrics.route_epoch_id,
                "switch_reason": metrics.switch_reason,
                "step_id": metrics.step_id,
                "task_family": metrics.task_family,
                "routing_mode": metrics.routing_mode,
            },
        )

    def record_recovery(self, event: GatewayRecoveryEvent) -> None:
        self.recovery_events.append(event)
        self.telemetry.record_recovery(event)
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

    def record_step_outcome(self, outcome: StepRoutingOutcome) -> None:
        key = (
            "",
            outcome.task_id,
            outcome.step_id,
        )
        self.step_outcomes = [
            item for item in self.step_outcomes
            if (
                "",
                item.task_id,
                item.step_id,
            ) != key
        ]
        self.step_outcomes.append(outcome)
        if len(self.step_outcomes) > self.limit:
            del self.step_outcomes[:len(self.step_outcomes) - self.limit]

    def record_decision(self, observation: GatewayDecisionObservation) -> None:
        self.decisions.append(observation)
        self.telemetry.record_decision(observation)
        if len(self.decisions) > self.limit:
            del self.decisions[:len(self.decisions) - self.limit]

    def record_mcp_call(self, observation: MCPCallObservation) -> None:
        self.mcp_calls.append(observation)
        self.telemetry.record_mcp_call(observation)
        if len(self.mcp_calls) > self.limit:
            del self.mcp_calls[:len(self.mcp_calls) - self.limit]

    def record_infrastructure(
        self,
        observation: GatewayInfrastructureObservation,
    ) -> None:
        self.telemetry.record_infrastructure(observation)
        if self.telemetry.deployment.external:
            self.infrastructure.append(observation)
            if len(self.infrastructure) > self.limit:
                del self.infrastructure[:len(self.infrastructure) - self.limit]

    def routing_analytics(self) -> GatewayRoutingAnalytics:
        route_histograms = self._route_histograms()
        return build_routing_analytics(
            self.attempts,
            self.records,
            self.outcomes,
            step_outcomes=self.step_outcomes,
            route_histograms=route_histograms,
        )

    def _route_histograms(
        self,
    ) -> dict[str, dict[str, HistogramSnapshot]]:
        route_histograms: dict[
            str, dict[str, HistogramSnapshot]
        ] = {}
        for attempt in self.attempts:
            key = route_id(
                attempt.provider,
                attempt.model_version or attempt.model,
                attempt.endpoint_id,
            )
            if key in route_histograms:
                continue
            selected: dict[str, HistogramSnapshot] = {}
            for name, short_name in (
                ("krelcode.scheduling.gateway.attempt.duration", "latency"),
                ("krelcode.scheduling.gateway.ttft", "ttft"),
            ):
                snapshot = self.telemetry.histogram_for_route(name, key)
                if snapshot is not None:
                    selected[short_name] = snapshot
            route_histograms[key] = selected
        return route_histograms

    def summary(self) -> Mapping[str, object]:
        routing = self.routing_analytics()
        route_histograms = self._route_histograms()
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
        completed_attempts = [
            item for item in self.attempts
            if item.outcome == "completed"
        ]
        latency_distribution = _latency_distribution([
            item.total_duration_ms for item in completed_attempts
        ])
        ttft_distribution = _latency_distribution([
            item.ttft_ms for item in completed_attempts
            if item.ttft_ms is not None
        ])
        return {
            "attempt_latency_distribution": latency_distribution,
            "attempt_ttft_distribution": ttft_distribution,
            "latency_p50_ms": latency_distribution["p50_ms"],
            "latency_p95_ms": latency_distribution["p95_ms"],
            "latency_p99_ms": latency_distribution["p99_ms"],
            "ttft_p50_ms": ttft_distribution["p50_ms"],
            "ttft_p95_ms": ttft_distribution["p95_ms"],
            "ttft_p99_ms": ttft_distribution["p99_ms"],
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
            "decision_observations": len(self.decisions),
            "decision_denials": sum(
                1 for item in self.decisions
                if item.result == "deny"),
            "mcp_calls": len(self.mcp_calls),
            "mcp_call_errors": sum(
                1 for item in self.mcp_calls
                if item.outcome != "completed"),
            "infrastructure_samples": len(self.infrastructure),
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
            "turn_model_switch_rate": (
                routing.turn_model_switch_rate),
            "cache_epoch_changes_per_turn": (
                routing.cache_epoch_changes_per_turn),
            "step_score_coverage": routing.step_score_coverage,
            "economy_step_acceptance_rate": (
                routing.economy_step_acceptance_rate),
            "return_to_premium_rate": routing.return_to_premium_rate,
            "switch_induced_rework_rate": (
                routing.switch_induced_rework_rate),
            "cost_per_accepted_step_usd": (
                routing.cost_per_accepted_step_usd),
            "cheap_model_false_acceptance_rate": (
                routing.cheap_model_false_acceptance_rate),
            "escalation_recall_rate": routing.escalation_recall_rate,
            "net_cost_after_cache_and_rework_usd": (
                routing.net_cost_after_cache_and_rework_usd),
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
            "task_family_routing": {
                item.task_family: item.to_dict()
                for item in routing.task_families
            },
            "histograms": {
                route: {
                    name: (
                        snapshot.to_dict()
                        if hasattr(snapshot, "to_dict") else snapshot
                    )
                    for name, snapshot in values.items()
                }
                for route, values in route_histograms.items()
            },
            "by_provider": by_provider,
            "percentile_source": (
                "bounded_histogram"
                if route_histograms else "insufficient_samples"),
        }


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(
        len(ordered) - 1,
        max(0, math.ceil(fraction * len(ordered)) - 1),
    )
    return round(ordered[index], 3)


def _latency_distribution(
    values: Sequence[float],
) -> dict[str, int | float | None]:
    return {
        "count": len(values),
        "p50_ms": _percentile(values, 0.50),
        "p95_ms": _percentile(values, 0.95),
        "p99_ms": _percentile(values, 0.99),
    }


def _attempt_usage_known(metrics: GatewayAttemptMetrics) -> bool:
    source = str(metrics.usage_source or "").strip().lower()
    settlement = str(metrics.settlement_status or "").strip().lower()
    return bool(
        source
        and source not in {"unknown", "unavailable", "missing"}
        and settlement
        and settlement not in {"unknown", "unknown_hold"}
        and not metrics.unknown_hold
    )


__all__ = ["InMemoryGatewayMetrics", "NullGatewayMetrics"]
