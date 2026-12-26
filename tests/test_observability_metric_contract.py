"""Bounded metrics, histogram export and reconstruction guarantees."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from krelcode.scheduling.benchmarks.trace_replay import ReplayMode, TraceReplayReport
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_request import GatewayCorrelation
from krelcode.contracts.observability_metrics import (
    DEFAULT_LATENCY_BUCKETS_MS,
    DEFAULT_OUTPUT_RATE_BUCKETS,
    HistogramSnapshot,
    MetricObservation,
    MetricValidationError,
    histogram_quantile,
    validate_metric_label_names,
)
from krelcode.core.events import RunStarted
from krelcode.core.redact import SecretRedactor
from krelcode.scheduling.gateway.metric_export import attempt_labels
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.observability import journal as journal_module
from krelcode.observability.journal import ObservabilitySink
from krelcode.observability.metric_export import InMemoryMetricExporter
from krelcode.observability.models import RunManifest
from krelcode.observability.otel_semconv import (
    OTEL_GENAI_MAPPING_VERSION,
    OTelSemanticMapper,
)


def _attempt(
    attempt_id: str,
    *,
    usage_source: str,
    settlement_status: str,
    input_tokens: int,
    duration_ms: float,
) -> GatewayAttemptMetrics:
    return GatewayAttemptMetrics(
        correlation=GatewayCorrelation(
            request_id=f"request-{attempt_id}",
            call_id=f"call-{attempt_id}",
            task_id="task-secret-cardinality",
            execution_id="execution-1",
            tenant_id="tenant-a",
            project_id="project-a",
        ),
        request_reservation_id="request-reservation-1",
        attempt_id=attempt_id,
        attempt_index=0,
        requested_model="logical-model",
        provider="provider-a",
        model="model-v1",
        adapter_version="adapter-v1",
        usage_source=usage_source,
        outcome="completed",
        started_at=1.0,
        finished_at=2.0,
        ttft_ms=80.0,
        total_duration_ms=duration_ms,
        input_tokens=input_tokens,
        output_tokens=2 if input_tokens else 0,
        attempt_reservation_id="attempt-reservation-1",
        settlement_status=settlement_status,
        logical_model="logical-model",
        model_version="v1",
        actual_cost_usd=0.01 if input_tokens else 0.0,
    )


def test_metric_labels_reject_task_identity_and_unknown_names() -> None:
    validate_metric_label_names(("provider", "route_id", "outcome"))
    with pytest.raises(MetricValidationError, match="高基数"):
        validate_metric_label_names(("provider", "task_id"))
    with pytest.raises(MetricValidationError, match="不允许标签"):
        MetricObservation(
            "krelcode.scheduling.gateway.attempts",
            value=1,
            labels={"task_id": "task-1"},
        )
    with pytest.raises(MetricValidationError, match="未注册"):
        MetricObservation("custom.unbounded.metric", value=1)


def test_unknown_usage_is_not_exported_as_zero_tokens() -> None:
    exporter = InMemoryMetricExporter()
    metrics = InMemoryGatewayMetrics(metric_exporter=exporter)
    unknown = _attempt(
        "unknown",
        usage_source="missing",
        settlement_status="unknown_hold",
        input_tokens=0,
        duration_ms=300,
    )
    known = _attempt(
        "known",
        usage_source="provider",
        settlement_status="settled",
        input_tokens=10,
        duration_ms=700,
    )
    metrics.record_attempt(unknown)
    metrics.record_attempt(known)

    unknown_labels = attempt_labels(unknown)
    known_labels = attempt_labels(known)
    assert exporter.counter_value(
        "krelcode.scheduling.gateway.usage_unknown", unknown_labels) == 1
    assert exporter.counter_value(
        "krelcode.scheduling.gateway.input_tokens", unknown_labels) == 0
    assert exporter.counter_value(
        "krelcode.scheduling.gateway.input_tokens", known_labels) == 10

    route = metrics.routing_analytics().routes[0]
    assert route.p95_latency_ms == 1_000
    assert route.p99_latency_ms == 1_000


def test_generation_performance_uses_token_timestamps() -> None:
    exporter = InMemoryMetricExporter()
    metrics = InMemoryGatewayMetrics(metric_exporter=exporter)
    attempt = replace(
        _attempt(
            "generation",
            usage_source="provider",
            settlement_status="settled",
            input_tokens=10,
            duration_ms=1_000,
        ),
        first_token_at=1.2,
        normal_finished_at=2.0,
        output_tokens=5,
    )

    metrics.record_attempt(attempt)

    assert exporter.histogram_values("krelcode.scheduling.gateway.tpot") == (200.0,)
    assert exporter.histogram_values(
        "krelcode.scheduling.gateway.output_tokens_per_second") == (6.25,)


def test_histogram_snapshot_reports_bucket_quantiles() -> None:
    snapshot = HistogramSnapshot(
        boundaries=DEFAULT_LATENCY_BUCKETS_MS,
        bucket_counts=(0, 1, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        count=3,
        total=250.0,
    )

    assert histogram_quantile(snapshot, 0.5) == 100
    assert histogram_quantile(snapshot, 0.95) == 100
    assert histogram_quantile(snapshot, 1.0) == 100


def test_observability_sink_exports_its_own_drop_metrics(
    tmp_path: Path,
) -> None:
    exporter = InMemoryMetricExporter()
    sink = ObservabilitySink(
        tmp_path,
        RunManifest(
            run_id="run-metric-self",
            started_at=1.0,
            workspace_root=str(tmp_path),
            code_version="1",
            provider="mock",
            model="mock",
            run_mode="test",
            permission_mode="default",
            config_hash="config",
            tool_catalog_hash="tools",
        ),
        SecretRedactor(),
        queue_size=1,
        metric_exporter=exporter,
    )
    sink.on_event(RunStarted("first", turn_id="turn-1"))
    sink.on_event(RunStarted("dropped", turn_id="turn-2"))

    assert exporter.counter_value(
        "krelcode.observability.events_dropped",
        {"reason": "queue_full", "kind": "journal"},
    ) == 1
    assert exporter.counter_value(
        "krelcode.observability.sequence_gaps") == 1


def test_observability_sink_exports_journal_write_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exporter = InMemoryMetricExporter()
    sink = ObservabilitySink(
        tmp_path,
        RunManifest(
            run_id="run-write-failure",
            started_at=1.0,
            workspace_root=str(tmp_path),
            code_version="1",
            provider="mock",
            model="mock",
            run_mode="test",
            permission_mode="default",
            config_hash="config",
            tool_catalog_hash="tools",
        ),
        SecretRedactor(),
        metric_exporter=exporter,
    )

    def fail_write(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr(journal_module, "append_jsonl", fail_write)

    async def scenario() -> None:
        await sink.start()
        await sink.submit(RunStarted("task", turn_id="turn-1"))
        await sink.flush()
        await sink.close()

    asyncio.run(scenario())

    assert sink.write_failures == 1
    assert exporter.counter_value(
        "krelcode.observability.write_failures",
        {"kind": "journal"},
    ) == 1


def test_otel_mapping_is_pinned_and_keeps_identifiers_out_of_labels() -> None:
    mapper = OTelSemanticMapper()
    mapped = mapper.map(MetricObservation(
        "krelcode.scheduling.gateway.input_tokens",
        value=12,
        labels={
            "provider": "provider-a",
            "logical_model": "logical-model",
            "usage_source": "provider",
        },
    ))

    assert mapped.name == "gen_ai.client.token.usage"
    assert mapped.value == 12
    assert mapped.attributes["gen_ai.token.type"] == "input"
    assert mapped.attributes["gen_ai.provider.name"] == "provider-a"
    assert mapped.mapping_version == OTEL_GENAI_MAPPING_VERSION
    assert mapper.manifest()["ids_as_metric_labels"] is False

    duration = mapper.map(MetricObservation(
        "krelcode.scheduling.gateway.attempt.duration",
        value=1_500,
        labels={"provider": "provider-a"},
        buckets=DEFAULT_LATENCY_BUCKETS_MS,
    ))
    assert duration.name == "gen_ai.client.operation.duration"
    assert duration.value == 1.5
    assert duration.unit == "s"

    tpot = mapper.map(MetricObservation(
        "krelcode.scheduling.gateway.tpot",
        value=120,
        labels={"provider": "provider-a"},
        buckets=DEFAULT_LATENCY_BUCKETS_MS,
    ))
    throughput = mapper.map(MetricObservation(
        "krelcode.scheduling.gateway.output_tokens_per_second",
        value=10,
        labels={"provider": "provider-a"},
        buckets=DEFAULT_OUTPUT_RATE_BUCKETS,
    ))
    assert (tpot.name, tpot.unit) == ("krelcode.scheduling.gateway.tpot", "ms")
    assert (
        throughput.name,
        throughput.unit,
    ) == ("krelcode.scheduling.gateway.output_tokens_per_second", "token/s")


def test_trace_report_explicitly_disclaims_equivalence() -> None:
    report = TraceReplayReport(
        trace_id="a" * 32,
        fixture_id="trace:a",
        evaluated=True,
        passed=True,
        original={"tool_count": 1},
    )

    assert report.mode is ReplayMode.CONTROLLED_RECONSTRUCTION
    assert report.equivalence_claimed is False
    assert report.limitations
    assert report.to_dict()["mode"] == "controlled_reconstruction"
