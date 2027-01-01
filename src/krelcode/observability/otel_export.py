"""Optional OpenTelemetry OTLP/HTTP exporter for Krelcode observability.

The adapter is deliberately isolated from the agent core: it consumes the
canonical semantic trace / validated metric observations, maps them through
``OTelSemanticMapper`` and owns the optional OpenTelemetry SDK dependency.
When no OTLP endpoint is explicitly configured, local observability keeps
working exactly as before.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping, Optional, Protocol, Sequence

from .. import __version__
from ..contracts.agent_semantics import AgentSemanticKind, AgentSemanticTrace
from ..contracts.observability_metrics import (
    METRIC_DEFINITIONS,
    MetricKind,
    MetricObservation,
)
from .models import EventEnvelope, RunManifest
from .health_stats import build_span_health_report
from .otel_semconv import (
    OTEL_GENAI_MAPPING_VERSION,
    OTelMappedMetric,
    OTelSemanticMapper,
)
from .semantic_trace import build_semantic_trace

DEFAULT_OTLP_ENDPOINT = "http://127.0.0.1:4318"
DEFAULT_SERVICE_NAME = "krelcode"
DEFAULT_TIMEOUT_SECONDS = 10.0


class OTelExportConfigError(ValueError):
    """OpenTelemetry exporter configuration is invalid."""


class OTelExportError(RuntimeError):
    """The optional OpenTelemetry SDK is missing or export failed."""


def _parse_bool(value: object, default: bool, name: str) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise OTelExportConfigError(f"observability.otel.{name} 必须是布尔值")


def _parse_headers(value: str, *, source: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in str(value or "").split(","):
        if not item.strip():
            continue
        key, separator, raw_value = item.partition("=")
        if not separator or not key.strip():
            raise OTelExportConfigError(
                f"{source} 必须是逗号分隔的 key=value")
        header_name = key.strip()
        header_value = urllib.parse.unquote(raw_value.strip())
        _validate_header(header_name, header_value)
        headers[header_name] = header_value
    return headers


def _validate_header(name: str, value: str) -> None:
    if not name or any(char.isspace() or char == ":" for char in name):
        raise OTelExportConfigError(f"OTel header 名称无效: {name!r}")
    if "\r" in value or "\n" in value or "\x00" in value:
        raise OTelExportConfigError(f"OTel header {name!r} 值不能包含换行")


def validate_otel_endpoint(value: str) -> str:
    endpoint = str(value or "").strip()
    if not endpoint:
        raise OTelExportConfigError("observability.otel.endpoint 不能为空")
    parsed = urllib.parse.urlparse(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise OTelExportConfigError(
            "observability.otel.endpoint 必须是合法 http/https URL")
    if parsed.username or parsed.password:
        raise OTelExportConfigError(
            "observability.otel.endpoint 不能包含凭据；认证请使用 headers/环境变量")
    return endpoint.rstrip("/")


def otel_signal_endpoint(endpoint: str, signal: str) -> str:
    """Resolve a base OTLP endpoint to the per-signal HTTP path."""
    base = validate_otel_endpoint(endpoint)
    suffix = f"/v1/{signal}"
    return base if base.endswith(suffix) else base + suffix


@dataclass(frozen=True)
class OTelExportConfig:
    enabled: bool = False
    endpoint: str = ""
    service_name: str = DEFAULT_SERVICE_NAME
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    export_traces: bool = True
    export_metrics: bool = True
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        headers = {
            str(name): str(value)
            for name, value in dict(self.headers).items()
        }
        for name, value in headers.items():
            _validate_header(name, value)
        object.__setattr__(self, "headers", MappingProxyType(headers))
        endpoint = str(self.endpoint or "").strip().rstrip("/")
        if endpoint:
            endpoint = validate_otel_endpoint(endpoint)
        elif self.enabled:
            endpoint = DEFAULT_OTLP_ENDPOINT
        object.__setattr__(self, "endpoint", endpoint)
        timeout = float(self.timeout_seconds)
        if timeout < 1.0 or timeout > 120.0:
            raise OTelExportConfigError(
                "observability.otel.timeout_seconds 必须在 1..120 之间")
        object.__setattr__(self, "timeout_seconds", timeout)
        service_name = str(self.service_name or "").strip()
        object.__setattr__(
            self,
            "service_name",
            service_name or DEFAULT_SERVICE_NAME,
        )

    @classmethod
    def from_config(
        cls,
        config: Mapping[str, object],
        *,
        environ: Optional[Mapping[str, str]] = None,
    ) -> "OTelExportConfig":
        env = os.environ if environ is None else environ
        observability = config.get("observability")
        raw_section = (
            observability.get("otel")
            if isinstance(observability, Mapping) else None)
        section = raw_section if isinstance(raw_section, Mapping) else {}
        enabled = _parse_bool(section.get("enabled"), False, "enabled")
        endpoint = str(
            section.get("endpoint")
            or env.get("OTEL_EXPORTER_OTLP_ENDPOINT")
            or ""
        ).strip()
        service_name = str(
            section.get("service_name")
            or env.get("OTEL_SERVICE_NAME")
            or DEFAULT_SERVICE_NAME
        ).strip() or DEFAULT_SERVICE_NAME
        raw_headers = section.get("headers")
        headers: dict[str, str] = {}
        if raw_headers is not None:
            if not isinstance(raw_headers, Mapping):
                raise OTelExportConfigError(
                    "observability.otel.headers 必须是映射")
            for name, value in raw_headers.items():
                _validate_header(str(name), str(value))
                headers[str(name)] = str(value)
        if not headers:
            headers = _parse_headers(
                env.get("OTEL_EXPORTER_OTLP_HEADERS", ""),
                source="OTEL_EXPORTER_OTLP_HEADERS",
            )
        timeout_value = section.get("timeout_seconds")
        try:
            timeout = (
                DEFAULT_TIMEOUT_SECONDS
                if timeout_value is None else float(timeout_value)
            )
        except (TypeError, ValueError) as exc:
            raise OTelExportConfigError(
                "observability.otel.timeout_seconds 必须是数字") from exc
        return cls(
            enabled=enabled,
            endpoint=endpoint if (enabled or endpoint) else "",
            service_name=service_name,
            headers=headers,
            export_traces=_parse_bool(
                section.get("export_traces"), True, "export_traces"),
            export_metrics=_parse_bool(
                section.get("export_metrics"), True, "export_metrics"),
            timeout_seconds=timeout,
        )


class OTelBackendPort(Protocol):
    """Low-level SDK backend used by :class:`OTelExporter`."""

    def emit_trace(
        self,
        trace: AgentSemanticTrace,
        resource_attributes: Mapping[str, str],
    ) -> None: ...

    def emit_metric(
        self,
        observation: MetricObservation,
        mapped: OTelMappedMetric,
    ) -> None: ...

    def shutdown(self) -> None: ...


def _normalize_hex_id(value: object, length: int) -> str:
    raw = str(value or "").strip().lower()
    if (
        len(raw) == length
        and raw != "0" * length
        and all(char in "0123456789abcdef" for char in raw)
    ):
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    if length == 32:
        return digest[:32]
    candidate = digest[:16]
    return candidate if candidate != "0" * 16 else digest[16:32]


class _QueuedIdGenerator:
    """Return explicitly queued W3C IDs for one semantic span at a time."""

    def __init__(self) -> None:
        self.next_span_id = 1
        self.next_trace_id = 1

    def generate_span_id(self) -> int:
        return int(self.next_span_id)

    def generate_trace_id(self) -> int:
        return int(self.next_trace_id)


def _ordered_spans(trace: AgentSemanticTrace) -> list[Any]:
    pending = list(trace.spans)
    ordered: list[Any] = []
    while pending:
        remaining = {span.span_id for span in pending}
        progressed = False
        for span in list(pending):
            if not span.parent_span_id or span.parent_span_id not in remaining:
                ordered.append(span)
                pending.remove(span)
                progressed = True
        if not progressed:
            ordered.extend(pending)
            break
    return ordered


class _SdkOTelBackend:
    """Thin lazy adapter over the optional OpenTelemetry SDK."""

    def __init__(self, config: OTelExportConfig) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._ids = _QueuedIdGenerator()
        self._tracer_provider: Any = None
        self._tracer: Any = None
        self._meter_provider: Any = None
        self._meter: Any = None
        self._instruments: dict[tuple[str, str, str], Any] = {}
        self._init_sdk()

    def _init_sdk(self) -> None:
        try:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
                OTLPMetricExporter,
            )
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import (
                PeriodicExportingMetricReader,
            )
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            from opentelemetry.sdk.trace.sampling import ALWAYS_ON
        except ImportError as exc:
            raise OTelExportError(
                "OpenTelemetry SDK 未安装；请执行 "
                "`pip install 'krelcode[otel]'` 或安装 "
                "opentelemetry-api/sdk/exporter-otlp-proto-http"
            ) from exc
        resource = Resource.create({
            "service.name": self.config.service_name,
            "service.version": __version__,
            "krelcode.otel.mapping_version": OTEL_GENAI_MAPPING_VERSION,
        })
        headers = dict(self.config.headers) or None
        timeout = max(1, int(round(self.config.timeout_seconds)))
        if self.config.export_traces:
            exporter = OTLPSpanExporter(
                endpoint=otel_signal_endpoint(self.config.endpoint, "traces"),
                headers=headers,
                timeout=timeout,
            )
            provider = TracerProvider(
                resource=resource,
                id_generator=self._ids,
                sampler=ALWAYS_ON,
            )
            provider.add_span_processor(BatchSpanProcessor(
                exporter,
                export_timeout_millis=int(self.config.timeout_seconds * 1000),
            ))
            self._tracer_provider = provider
            self._tracer = provider.get_tracer(
                "krelcode.observability", __version__)
        if self.config.export_metrics:
            metric_exporter = OTLPMetricExporter(
                endpoint=otel_signal_endpoint(self.config.endpoint, "metrics"),
                headers=headers,
                timeout=timeout,
            )
            reader = PeriodicExportingMetricReader(metric_exporter)
            provider = MeterProvider(resource=resource, metric_readers=[reader])
            self._meter_provider = provider
            self._meter = provider.get_meter(
                "krelcode.observability", __version__)

    def emit_trace(
        self,
        trace: AgentSemanticTrace,
        resource_attributes: Mapping[str, str],
    ) -> None:
        if self._tracer is None or self._tracer_provider is None:
            raise OTelExportError("OTel trace exporter 未启用")
        from opentelemetry.trace import (
            Link,
            NonRecordingSpan,
            SpanContext,
            SpanKind,
            Status,
            StatusCode,
            TraceFlags,
            set_span_in_context,
        )
        mapper = OTelSemanticMapper()
        contexts: dict[str, Any] = {}
        health_by_span = build_span_health_report(trace).get("by_span_id")
        with self._lock:
            for span in _ordered_spans(trace):
                health = (health_by_span.get(span.span_id)
                          if isinstance(health_by_span, Mapping) else None)
                mapped = mapper.map_span(span, health=health)
                mapped_attributes = mapped.get("attributes")
                attributes: dict[str, Any] = {
                    "krelcode.semantic.span_id": span.span_id,
                    "krelcode.semantic.parent_span_id": span.parent_span_id,
                    "krelcode.semantic.duration_ms": (
                        span.duration_ms if span.duration_ms is not None else 0.0
                    ),
                }
                if isinstance(mapped_attributes, Mapping):
                    attributes.update({
                        str(key): str(value)
                        for key, value in mapped_attributes.items()
                    })
                attributes.update({
                    str(key): str(value)
                    for key, value in resource_attributes.items()
                })
                if span.input_summary:
                    attributes["krelcode.semantic.input_summary"] = span.input_summary
                if span.output_summary:
                    attributes["krelcode.semantic.output_summary"] = span.output_summary
                if span.error:
                    attributes["krelcode.semantic.error"] = span.error
                if span.source_event_ids:
                    attributes["krelcode.semantic.source_event_count"] = len(
                        span.source_event_ids)
                parent_context = contexts.get(span.parent_span_id)
                trace_int = int(
                    _normalize_hex_id(span.trace_id or trace.trace_id, 32), 16)
                span_int = int(_normalize_hex_id(span.span_id, 16), 16)
                self._ids.next_trace_id = trace_int
                self._ids.next_span_id = span_int
                context = (
                    set_span_in_context(NonRecordingSpan(parent_context))
                    if parent_context is not None else None
                )
                links = []
                for link in span.links:
                    link_trace = int(
                        _normalize_hex_id(link.trace_id, 32), 16)
                    link_span = int(_normalize_hex_id(link.span_id, 16), 16)
                    links.append(Link(
                        SpanContext(
                            trace_id=link_trace,
                            span_id=link_span,
                            is_remote=True,
                            trace_flags=TraceFlags(TraceFlags.SAMPLED),
                        ),
                        {"krelcode.link.relation": link.relation},
                    ))
                otel_span = self._tracer.start_span(
                    span.name or "krelcode.span",
                    context=context,
                    kind=(
                        SpanKind.CLIENT
                        if AgentSemanticKind(span.kind) in {
                            AgentSemanticKind.LLM,
                            AgentSemanticKind.TOOL,
                            AgentSemanticKind.RETRIEVAL,
                        } else SpanKind.INTERNAL
                    ),
                    attributes=attributes,
                    links=links,
                    start_time=_nanoseconds(span.started_at, fallback_ns=time.time_ns()),
                )
                status_value = str(mapped.get("status") or "")
                if status_value == "succeeded":
                    otel_span.set_status(Status(StatusCode.OK))
                elif status_value in {
                    "failed", "denied", "cancelled", "interrupted",
                }:
                    otel_span.set_status(Status(
                        StatusCode.ERROR, span.error or status_value))
                otel_span.end(end_time=_nanoseconds(
                    span.ended_at or span.started_at,
                    fallback_ns=_nanoseconds(span.started_at, fallback_ns=time.time_ns()),
                ))
                contexts[span.span_id] = otel_span.get_span_context()
            flushed = self._tracer_provider.force_flush(
                timeout_millis=int(self.config.timeout_seconds * 1000))
            if flushed is False:
                raise OTelExportError("OTel trace flush 超时")

    def emit_metric(
        self,
        observation: MetricObservation,
        mapped: OTelMappedMetric,
    ) -> None:
        if self._meter is None:
            raise OTelExportError("OTel metric exporter 未启用")
        definition = METRIC_DEFINITIONS.get(observation.name)
        if definition is None:
            raise OTelExportError(f"未注册的指标: {observation.name}")
        kind = MetricKind(definition.kind)
        key = (mapped.name, mapped.unit, kind.value)
        attributes = dict(mapped.attributes)
        with self._lock:
            instrument = self._instruments.get(key)
            if instrument is None:
                if kind is MetricKind.COUNTER:
                    instrument = self._meter.create_counter(
                        mapped.name, unit=mapped.unit)
                else:
                    instrument = self._meter.create_histogram(
                        mapped.name, unit=mapped.unit)
                self._instruments[key] = instrument
            if kind is MetricKind.COUNTER:
                instrument.add(mapped.value, attributes=attributes)
            else:
                instrument.record(mapped.value, attributes=attributes)

    def shutdown(self) -> None:
        with self._lock:
            if self._tracer_provider is not None:
                try:
                    self._tracer_provider.force_flush(
                        timeout_millis=int(self.config.timeout_seconds * 1000))
                finally:
                    self._tracer_provider.shutdown()
                self._tracer_provider = None
                self._tracer = None
            if self._meter_provider is not None:
                self._meter_provider.shutdown()
                self._meter_provider = None
                self._meter = None


def _nanoseconds(value: float, *, fallback_ns: int) -> int:
    seconds = float(value or 0.0)
    if seconds <= 0:
        return fallback_ns
    return max(1, int(round(seconds * 1_000_000_000)))


class OTelExporter:
    """Fail-open OTLP exporter for semantic traces and registered metrics."""

    def __init__(
        self,
        config: OTelExportConfig,
        *,
        backend: Optional[OTelBackendPort] = None,
    ) -> None:
        self.config = config
        self.last_error = ""
        self.exported_traces = 0
        self.exported_spans = 0
        self.exported_metrics = 0
        self.failed_exports = 0
        self._lock = threading.RLock()
        self._mapper = OTelSemanticMapper()
        self._shutdown = False
        self._backend: Optional[OTelBackendPort] = backend
        if config.enabled and self._backend is None:
            self._backend = _SdkOTelBackend(config)

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled and self._backend is not None)

    def _record_failure(self, kind: str, exc: BaseException) -> None:
        with self._lock:
            self.failed_exports += 1
            self.last_error = f"{kind}: {type(exc).__name__}: {exc}"

    def export_trace(
        self,
        trace: AgentSemanticTrace,
        *,
        resource_attributes: Optional[Mapping[str, str]] = None,
    ) -> bool:
        if not self.config.enabled or not self.config.export_traces:
            return True
        if self._backend is None:
            return True
        if not trace.spans:
            return True
        resources = {
            "service.name": self.config.service_name,
            "service.version": __version__,
            "krelcode.semantic.mapping_version": OTEL_GENAI_MAPPING_VERSION,
        }
        resources.update({
            str(key): str(value)
            for key, value in dict(resource_attributes or {}).items()
        })
        if trace.session_id:
            resources.setdefault("krelcode.session_id", trace.session_id)
            resources.setdefault("gen_ai.conversation.id", trace.session_id)
        try:
            self._backend.emit_trace(trace, resources)
        except Exception as exc:
            self._record_failure("trace", exc)
            return False
        with self._lock:
            self.exported_traces += 1
            self.exported_spans += len(trace.spans)
        return True

    def export_run(
        self,
        manifest: RunManifest,
        events: Sequence[EventEnvelope],
    ) -> bool:
        if not self.config.enabled or not self.config.export_traces:
            return True
        if not events:
            return True
        try:
            trace = build_semantic_trace(events)
        except Exception as exc:
            self._record_failure("trace", exc)
            return False
        resources = {
            "krelcode.run_id": manifest.run_id,
            "krelcode.session_id": manifest.session_id,
            **(
                {"gen_ai.conversation.id": manifest.session_id}
                if manifest.session_id else {}
            ),
            "krelcode.provider": manifest.provider,
            "krelcode.model": manifest.model,
            "krelcode.run_mode": manifest.run_mode,
            "krelcode.permission_mode": manifest.permission_mode,
            "krelcode.code_version": manifest.code_version,
            "krelcode.experiment_id": manifest.experiment_id,
        }
        return self.export_trace(trace, resource_attributes=resources)

    def export_metric(self, observation: MetricObservation) -> None:
        if (
            not self.config.enabled
            or not self.config.export_metrics
            or self._backend is None
        ):
            return
        try:
            mapped = self._mapper.map(observation)
            self._backend.emit_metric(observation, mapped)
        except Exception as exc:
            self._record_failure("metric", exc)
            return
        with self._lock:
            self.exported_metrics += 1

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            backend = self._backend
        if backend is None:
            return
        try:
            backend.shutdown()
        except Exception as exc:
            self._record_failure("shutdown", exc)


class OTelMetricExporter:
    """``MetricExporterPort`` adapter that forwards to an ``OTelExporter``."""

    def __init__(self, exporter: OTelExporter) -> None:
        self.exporter = exporter

    def export(self, observation: MetricObservation) -> None:
        self.exporter.export_metric(observation)


__all__ = [
    "DEFAULT_OTLP_ENDPOINT",
    "OTelBackendPort",
    "OTelExportConfig",
    "OTelExportConfigError",
    "OTelExportError",
    "OTelExporter",
    "OTelMetricExporter",
    "otel_signal_endpoint",
    "validate_otel_endpoint",
]
