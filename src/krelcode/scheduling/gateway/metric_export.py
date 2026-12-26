"""Bounded Gateway metric observations and local fixed histograms."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Optional

from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics, GatewayStreamMetrics
from krelcode.contracts.gateway_reliability import GatewayRecoveryEvent
from krelcode.contracts.gateway_diagnostics import GatewayDecisionObservation, GatewayDecisionStage, GatewayDeploymentProfile, GatewayFailureOrigin, GatewayInfrastructureObservation, MCPCallObservation, MCPTrafficClass
from krelcode.contracts.observability_metrics import DEFAULT_COUNT_BUCKETS, DEFAULT_LATENCY_BUCKETS_MS, DEFAULT_OUTPUT_RATE_BUCKETS, HistogramSnapshot, MetricExporterPort, MetricObservation
from .attempt_diagnostics import (
    attempt_failure_origin,
    attempt_stage_durations,
)


class _Histogram:
    def __init__(self, boundaries: tuple[float, ...]) -> None:
        self.boundaries = boundaries
        self.counts = [0] * (len(boundaries) + 1)
        self.count = 0
        self.total = 0.0

    def observe(self, value: float) -> None:
        selected = max(0.0, float(value))
        index = len(self.boundaries)
        for position, bound in enumerate(self.boundaries):
            if selected <= bound:
                index = position
                break
        self.counts[index] += 1
        self.count += 1
        self.total += selected

    def snapshot(self) -> HistogramSnapshot:
        return HistogramSnapshot(
            boundaries=self.boundaries,
            bucket_counts=tuple(self.counts),
            count=self.count,
            total=self.total,
        )


class GatewayMetricTelemetry:
    """Validate and aggregate Attempt metrics without high-cardinality IDs."""

    def __init__(
        self,
        exporter: Optional[MetricExporterPort] = None,
        *,
        latency_buckets_ms: tuple[float, ...] = DEFAULT_LATENCY_BUCKETS_MS,
        output_rate_buckets: tuple[
            float, ...] = DEFAULT_OUTPUT_RATE_BUCKETS,
        deployment: GatewayDeploymentProfile | None = None,
    ) -> None:
        self.exporter = exporter
        self.latency_buckets_ms = tuple(sorted(
            float(item) for item in latency_buckets_ms))
        self.output_rate_buckets = tuple(sorted(
            float(item) for item in output_rate_buckets))
        self.deployment = deployment or GatewayDeploymentProfile()
        self._lock = threading.RLock()
        self._histograms: dict[
            tuple[str, tuple[tuple[str, str], ...]], _Histogram
        ] = {}
        self._route_histograms: dict[
            tuple[str, str], _Histogram
        ] = {}

    def record_attempt(self, attempt: GatewayAttemptMetrics) -> None:
        labels = attempt_labels(attempt)
        self.counter("krelcode.scheduling.gateway.attempts", labels)
        self.histogram(
            "krelcode.scheduling.gateway.attempt.duration",
            attempt.total_duration_ms,
            labels,
        )
        if attempt.ttft_ms is not None:
            self.histogram(
                "krelcode.scheduling.gateway.ttft", attempt.ttft_ms, labels)
        stages = attempt_stage_durations(attempt)
        for name, value in (
            ("gateway_pre_upstream", stages.gateway_pre_upstream_ms),
            ("upstream_headers_wait", stages.upstream_headers_wait_ms),
            ("headers_to_first_byte", stages.headers_to_first_byte_ms),
            (
                "first_byte_to_generation",
                stages.first_byte_to_generation_ms,
            ),
            ("generation", stages.generation_ms),
            ("post_generation", stages.post_generation_ms),
        ):
            if value is not None:
                self.histogram(
                    f"krelcode.scheduling.gateway.stage.{name}", value, labels)
        origin = attempt_failure_origin(attempt)
        if origin is not GatewayFailureOrigin.COMPLETED:
            failure_labels = {
                **dict(labels),
                "failure_origin": origin.value,
            }
            self.counter("krelcode.scheduling.gateway.failures", failure_labels)
        generation = _generation_performance(attempt)
        if generation is not None:
            tpot_ms, tokens_per_second = generation
            if tpot_ms is not None:
                self.histogram(
                    "krelcode.scheduling.gateway.tpot", tpot_ms, labels)
            if tokens_per_second is not None:
                self.histogram(
                    "krelcode.scheduling.gateway.output_tokens_per_second",
                    tokens_per_second,
                    labels,
                    buckets=self.output_rate_buckets,
                )
        if attempt_usage_known(attempt):
            self.counter(
                "krelcode.scheduling.gateway.input_tokens",
                labels,
                amount=attempt.input_tokens,
            )
            self.counter(
                "krelcode.scheduling.gateway.output_tokens",
                labels,
                amount=attempt.output_tokens,
            )
            self.counter(
                "krelcode.scheduling.gateway.cache_read_tokens",
                labels,
                amount=attempt.cache_read_tokens,
            )
            self.counter(
                "krelcode.scheduling.gateway.cache_creation_tokens",
                labels,
                amount=attempt.cache_creation_tokens,
            )
            self.counter(
                "krelcode.scheduling.gateway.settled_cost",
                labels,
                amount=attempt.actual_cost_usd,
            )
        else:
            self.counter("krelcode.scheduling.gateway.usage_unknown", labels)
        if attempt.unknown_hold:
            self.counter("krelcode.scheduling.gateway.unknown_hold", labels)

    def record_stream(self, stream: GatewayStreamMetrics) -> None:
        labels = stream_labels(stream)
        self.histogram(
            "krelcode.scheduling.gateway.stream.duration",
            stream.total_duration_ms,
            labels,
        )
        self.histogram(
            "krelcode.scheduling.gateway.stream.idle",
            stream.max_stream_idle_ms,
            labels,
        )

    def record_recovery(self, event: GatewayRecoveryEvent) -> None:
        kind = str(getattr(event.kind, "value", event.kind))
        name = (
            "krelcode.scheduling.gateway.retry"
            if kind == "retry_scheduled"
            else "krelcode.scheduling.gateway.fallback"
            if kind == "fallback_selected"
            else ""
        )
        if not name:
            return
        labels = {
            "layer": "llm",
            "provider": str(event.provider or ""),
            "logical_model": str(
                event.metadata.get("logical_model") or event.model or ""),
            "outcome": kind,
        }
        self.counter(name, labels)

    def record_decision(
        self,
        observation: GatewayDecisionObservation,
    ) -> None:
        self.counter("krelcode.scheduling.gateway.decisions", _labels({
            "layer": observation.layer,
            "stage": GatewayDecisionStage(observation.stage).value,
            "result": observation.result,
            "action": observation.action,
            "reason_code": observation.reason_code,
            "provider": observation.provider,
            "model": observation.model,
            "route_id": observation.route_id,
        }))

    def record_mcp_call(self, observation: MCPCallObservation) -> None:
        labels = _labels({
            "server": observation.server,
            "method": observation.method,
            "traffic_class": MCPTrafficClass(observation.traffic_class).value,
            "transport": observation.transport,
            "protocol_version": observation.protocol_version,
            "direction": observation.direction,
            "outcome": observation.outcome,
            "error_class": observation.error_class,
        })
        self.counter("krelcode.execution.mcp.calls", labels)
        if observation.duration_ms >= 0:
            self.histogram(
                "krelcode.execution.mcp.call.duration",
                observation.duration_ms,
                labels,
            )

    def record_infrastructure(
        self,
        observation: GatewayInfrastructureObservation,
    ) -> None:
        if not self.deployment.external:
            return
        labels = _labels({
            "instance_id": observation.instance_id,
            "outcome": observation.outcome,
        })
        self.histogram(
            "krelcode.scheduling.gateway.infrastructure.active_connections",
            float(observation.active_connections),
            labels,
            buckets=DEFAULT_COUNT_BUCKETS,
        )
        self.histogram(
            "krelcode.scheduling.gateway.infrastructure.connection_wait",
            observation.connection_wait_ms,
            labels,
        )
        self.histogram(
            "krelcode.scheduling.gateway.infrastructure.requests_running",
            float(observation.requests_running),
            labels,
            buckets=DEFAULT_COUNT_BUCKETS,
        )

    def counter(
        self,
        name: str,
        labels: Mapping[str, str],
        *,
        amount: float = 1.0,
    ) -> None:
        self._export(MetricObservation(
            name=name,
            value=max(0.0, float(amount)),
            labels=labels,
        ))

    def histogram(
        self,
        name: str,
        value: float,
        labels: Mapping[str, str],
        *,
        buckets: tuple[float, ...] | None = None,
    ) -> None:
        if value < 0:
            return
        observation = MetricObservation(
            name=name,
            value=float(value),
            labels=labels,
            buckets=buckets or self.latency_buckets_ms,
        )
        self._export(observation)
        key = (name, tuple(sorted(dict(labels).items())))
        with self._lock:
            histogram = self._histograms.setdefault(
                key, _Histogram(buckets or self.latency_buckets_ms))
            histogram.observe(value)
            route = str(dict(labels).get("route_id") or "")
            if route:
                route_histogram = self._route_histograms.setdefault(
                    (name, route),
                    _Histogram(buckets or self.latency_buckets_ms),
                )
                route_histogram.observe(value)

    def histogram_snapshot(
        self,
        name: str,
        labels: Mapping[str, str],
    ) -> HistogramSnapshot | None:
        key = (name, tuple(sorted(dict(labels).items())))
        with self._lock:
            histogram = self._histograms.get(key)
            return histogram.snapshot() if histogram is not None else None

    def histogram_for_route(
        self,
        name: str,
        route_id: str,
    ) -> HistogramSnapshot | None:
        with self._lock:
            histogram = self._route_histograms.get((name, route_id))
            if histogram is not None:
                return histogram.snapshot()
        return None

    def _export(self, observation: MetricObservation) -> None:
        if self.exporter is None:
            return
        try:
            self.exporter.export(observation)
        except Exception:
            # Export remains outside the request critical path.
            return


def attempt_labels(attempt: GatewayAttemptMetrics) -> dict[str, str]:
    return _labels({
        "layer": "llm",
        "provider": attempt.provider,
        "logical_model": attempt.logical_model or attempt.model,
        "model_version": attempt.model_version or attempt.model,
        "route_id": route_id(
            attempt.provider,
            attempt.model_version or attempt.model,
            attempt.endpoint_id,
        ),
        "endpoint_id": attempt.endpoint_id,
        "outcome": attempt.outcome,
        "error_kind": attempt.error_kind,
        "termination": attempt.termination,
        "usage_source": attempt.usage_source,
        "settlement_status": attempt.settlement_status,
        "route_tier": attempt.route_tier,
        "routing_mode": attempt.routing_mode,
        "switch_reason": attempt.switch_reason,
    })


def stream_labels(stream: GatewayStreamMetrics) -> dict[str, str]:
    return _labels({
        "layer": "llm",
        "provider": stream.provider,
        "logical_model": stream.model,
        "route_id": route_id(stream.provider, stream.model, ""),
        "outcome": stream.outcome,
        "termination": stream.termination,
    })


def _labels(values: Mapping[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in values.items()
        if str(value) != ""
    }


def attempt_usage_known(attempt: GatewayAttemptMetrics) -> bool:
    source = str(attempt.usage_source or "").strip().lower()
    settlement = str(attempt.settlement_status or "").strip().lower()
    return bool(
        source
        and source not in {"unknown", "unavailable", "missing"}
        and settlement
        and settlement not in {"unknown", "unknown_hold"}
        and not attempt.unknown_hold
    )


def _generation_performance(
    attempt: GatewayAttemptMetrics,
) -> tuple[float | None, float | None] | None:
    if not attempt_usage_known(attempt):
        return None
    first_token_at = float(attempt.first_token_at or 0.0)
    finished_at = float(
        attempt.normal_finished_at or attempt.finished_at or 0.0)
    if (
        first_token_at <= 0
        or finished_at <= first_token_at
        or attempt.output_tokens <= 0
    ):
        return None
    generation_ms = (finished_at - first_token_at) * 1000.0
    tpot_ms = (
        generation_ms / (attempt.output_tokens - 1)
        if attempt.output_tokens > 1 else None
    )
    tokens_per_second = attempt.output_tokens / (generation_ms / 1000.0)
    return tpot_ms, tokens_per_second


def route_id(provider: str, model: str, endpoint_id: str) -> str:
    base = f"{str(provider or '').strip()}/{str(model or '').strip()}"
    endpoint = str(endpoint_id or "").strip()
    return f"{base}@{endpoint}" if endpoint else base


__all__ = [
    "GatewayMetricTelemetry",
    "attempt_labels",
    "attempt_usage_known",
    "route_id",
    "stream_labels",
]
