"""OpenTelemetry exporter adapter tests (no SDK required)."""

from __future__ import annotations

import asyncio
import builtins
from pathlib import Path
from typing import Mapping, Sequence

import pytest

from krelcode.contracts.observability_metrics import (
    DEFAULT_LATENCY_BUCKETS_MS,
    MetricObservation,
)
from krelcode.core.events import RunFinished, RunStarted
from krelcode.core.redact import SecretRedactor
from krelcode.observability.journal import ObservabilitySink
from krelcode.observability.metric_export import (
    CompositeMetricExporter,
    InMemoryMetricExporter,
)
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.otel_export import (
    OTelExportConfig,
    OTelExportConfigError,
    OTelExportError,
    OTelExporter,
    OTelMetricExporter,
    _SdkOTelBackend,
    otel_signal_endpoint,
    validate_otel_endpoint,
)


def _manifest(tmp_path: Path, run_id: str = "run-otel") -> RunManifest:
    return RunManifest(
        run_id=run_id,
        started_at=1.0,
        workspace_root=str(tmp_path),
        code_version="1.0",
        provider="mock",
        model="mock-model",
        run_mode="test",
        permission_mode="default",
        config_hash="config",
        tool_catalog_hash="tools",
        session_id="session-1",
    )


def _events() -> tuple[EventEnvelope, ...]:
    return (
        EventEnvelope(
            run_id="run-otel",
            sequence=1,
            timestamp=1.0,
            kind="run",
            name="run_started",
            trace_id="a" * 32,
            session_id="session-1",
            payload={},
        ),
        EventEnvelope(
            run_id="run-otel",
            sequence=2,
            timestamp=2.0,
            kind="run",
            name="run_finished",
            trace_id="a" * 32,
            session_id="session-1",
            payload={"reason": "done"},
        ),
    )


class FakeBackend:
    def __init__(self) -> None:
        self.traces: list[tuple[object, Mapping[str, str]]] = []
        self.metrics: list[tuple[MetricObservation, object]] = []
        self.shutdowns = 0
        self.fail_trace = False
        self.fail_metric = False

    def emit_trace(self, trace: object, resource: Mapping[str, str]) -> None:
        if self.fail_trace:
            raise RuntimeError("trace boom")
        self.traces.append((trace, dict(resource)))

    def emit_metric(self, observation: MetricObservation, mapped: object) -> None:
        if self.fail_metric:
            raise RuntimeError("metric boom")
        self.metrics.append((observation, mapped))

    def shutdown(self) -> None:
        self.shutdowns += 1


class FakeRunExporter:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.last_error = "export failed" if not result else ""
        self.calls: list[tuple[RunManifest, tuple[EventEnvelope, ...]]] = []
        self.shutdowns = 0

    def export_run(
        self,
        manifest: RunManifest,
        events: Sequence[EventEnvelope],
    ) -> bool:
        self.calls.append((manifest, tuple(events)))
        return self.result

    def shutdown(self) -> None:
        self.shutdowns += 1


def test_otel_config_parses_section_and_standard_env() -> None:
    config = OTelExportConfig.from_config(
        {
            "observability": {
                "otel": {
                    "enabled": True,
                    "service_name": "krelcode-test",
                    "export_traces": False,
                    "export_metrics": True,
                    "timeout_seconds": 15,
                },
            },
        },
        environ={
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://collector.example/api/public/otel",
            "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic%20abc, X-Tenant=krelcode",
        },
    )
    assert config.enabled is True
    assert config.endpoint == "https://collector.example/api/public/otel"
    assert config.service_name == "krelcode-test"
    assert config.export_traces is False
    assert config.export_metrics is True
    assert config.timeout_seconds == 15.0
    assert dict(config.headers) == {
        "Authorization": "Basic abc",
        "X-Tenant": "krelcode",
    }
    assert "Basic abc" not in repr(config)


def test_otel_config_is_disabled_by_default_and_uses_local_default_when_enabled() -> None:
    disabled = OTelExportConfig.from_config({}, environ={})
    assert disabled.enabled is False
    assert disabled.endpoint == ""

    enabled = OTelExportConfig.from_config(
        {"observability": {"otel": {"enabled": True}}},
        environ={},
    )
    assert enabled.enabled is True
    assert enabled.endpoint == "http://127.0.0.1:4318"


def test_otel_config_rejects_invalid_values() -> None:
    with pytest.raises(OTelExportConfigError):
        validate_otel_endpoint("ftp://example.com")
    with pytest.raises(OTelExportConfigError):
        validate_otel_endpoint("https://user:pass@example.com")
    with pytest.raises(OTelExportConfigError):
        OTelExportConfig.from_config(
            {"observability": {"otel": {
                "enabled": True,
                "headers": {"X-Test": "bad\nvalue"},
            }}},
            environ={},
        )
    with pytest.raises(OTelExportConfigError):
        OTelExportConfig.from_config(
            {"observability": {"otel": {
                "enabled": True,
                "timeout_seconds": 0,
            }}},
            environ={},
        )
    with pytest.raises(OTelExportConfigError):
        OTelExportConfig.from_config(
            {"observability": {"otel": {
                "enabled": "maybe",
            }}},
            environ={},
        )


def test_otel_signal_endpoint_appends_signal_path_once() -> None:
    assert otel_signal_endpoint(
        "http://127.0.0.1:4318/", "traces"
    ) == "http://127.0.0.1:4318/v1/traces"
    assert otel_signal_endpoint(
        "https://example.com/custom/v1/traces", "traces"
    ) == "https://example.com/custom/v1/traces"
    assert otel_signal_endpoint(
        "https://example.com/otel", "metrics"
    ) == "https://example.com/otel/v1/metrics"


def test_otel_exporter_maps_traces_and_metrics_through_backend() -> None:
    backend = FakeBackend()
    exporter = OTelExporter(
        OTelExportConfig(
            enabled=True,
            endpoint="http://127.0.0.1:4318",
            service_name="krelcode-test",
        ),
        backend=backend,
    )
    events = _events()
    manifest = _manifest(Path("/tmp"))

    assert exporter.export_run(manifest, events) is True
    assert exporter.exported_traces == 1
    assert exporter.exported_spans > 0
    trace, resources = backend.traces[0]
    assert getattr(trace, "spans")
    assert resources["service.name"] == "krelcode-test"
    assert resources["krelcode.run_id"] == "run-otel"
    assert resources["krelcode.session_id"] == "session-1"
    assert resources["gen_ai.conversation.id"] == "session-1"

    observation = MetricObservation(
        "krelcode.scheduling.gateway.attempt.duration",
        1_500.0,
        labels={"provider": "provider-a"},
        buckets=DEFAULT_LATENCY_BUCKETS_MS,
    )
    exporter.export_metric(observation)
    assert exporter.exported_metrics == 1
    _, mapped = backend.metrics[0]
    assert getattr(mapped, "name") == "gen_ai.client.operation.duration"
    assert getattr(mapped, "value") == 1.5
    assert getattr(mapped, "unit") == "s"

    exporter.shutdown()
    exporter.shutdown()
    assert backend.shutdowns == 1


def test_otel_exporter_is_fail_open_and_records_failures() -> None:
    backend = FakeBackend()
    backend.fail_trace = True
    backend.fail_metric = True
    exporter = OTelExporter(
        OTelExportConfig(enabled=True, endpoint="http://127.0.0.1:4318"),
        backend=backend,
    )

    assert exporter.export_run(_manifest(Path("/tmp")), _events()) is False
    assert exporter.failed_exports == 1
    assert "trace boom" in exporter.last_error

    exporter.export_metric(MetricObservation(
        "krelcode.scheduling.gateway.attempt.duration",
        1_500.0,
        labels={"provider": "provider-a"},
        buckets=DEFAULT_LATENCY_BUCKETS_MS,
    ))
    assert exporter.failed_exports == 2
    assert "metric boom" in exporter.last_error


def test_otel_exporter_disabled_is_noop() -> None:
    backend = FakeBackend()
    exporter = OTelExporter(OTelExportConfig(enabled=False), backend=backend)
    assert exporter.export_run(_manifest(Path("/tmp")), _events()) is True
    exporter.export_metric(MetricObservation(
        "krelcode.observability.sequence_gaps", 1.0))
    assert backend.traces == []
    assert backend.metrics == []
    assert exporter.exported_traces == 0


def test_sdk_backend_reports_missing_optional_dependency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object):
        if name.startswith("opentelemetry"):
            raise ImportError("not installed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(OTelExportError, match="opentelemetry"):
        _SdkOTelBackend(OTelExportConfig(
            enabled=True, endpoint="http://127.0.0.1:4318"))


def test_composite_metric_exporter_fans_out() -> None:
    memory = InMemoryMetricExporter()
    backend = FakeBackend()
    otel = OTelExporter(
        OTelExportConfig(enabled=True, endpoint="http://127.0.0.1:4318"),
        backend=backend,
    )
    composite = CompositeMetricExporter((memory, OTelMetricExporter(otel)))
    composite.export(MetricObservation(
        "krelcode.observability.sequence_gaps", 1.0))
    assert memory.counter_value("krelcode.observability.sequence_gaps") == 1.0
    assert len(backend.metrics) == 1


def test_sink_exports_journal_trace_on_close(tmp_path: Path) -> None:
    fake = FakeRunExporter()

    async def scenario() -> ObservabilitySink:
        sink = ObservabilitySink(
            tmp_path,
            _manifest(tmp_path, "run-sink-otel"),
            SecretRedactor(),
            queue_size=8,
            trace_exporter=fake,
        )
        await sink.start()
        await sink.submit(RunStarted("hello", turn_id="turn-1"))
        await sink.submit(RunFinished("done", turn_id="turn-1"))
        await sink.close()
        return sink

    sink = asyncio.run(scenario())
    assert sink.last_error == ""
    assert len(fake.calls) == 1
    manifest, events = fake.calls[0]
    assert manifest.run_id == "run-sink-otel"
    assert [event.name for event in events] == ["run_started", "run_finished"]
    assert fake.shutdowns == 1


def test_sink_surfaces_trace_export_failure(tmp_path: Path) -> None:
    fake = FakeRunExporter(result=False)

    async def scenario() -> ObservabilitySink:
        sink = ObservabilitySink(
            tmp_path,
            _manifest(tmp_path, "run-sink-fail"),
            SecretRedactor(),
            queue_size=8,
            trace_exporter=fake,
        )
        await sink.start()
        await sink.submit(RunStarted("hello", turn_id="turn-1"))
        await sink.close()
        return sink

    sink = asyncio.run(scenario())
    assert "trace export" in sink.last_error
    assert "export failed" in sink.last_error
    assert fake.shutdowns == 1
