"""Low-cardinality metric contracts and bounded histogram snapshots."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence


class MetricKind(str, Enum):
    COUNTER = "counter"
    HISTOGRAM = "histogram"


class MetricDefinition:
    __slots__ = ("name", "kind", "unit", "allowed_labels")

    def __init__(
        self,
        name: str,
        kind: MetricKind | str,
        *,
        unit: str,
        allowed_labels: Sequence[str],
    ) -> None:
        self.name = str(name)
        self.kind = MetricKind(kind)
        self.unit = str(unit)
        self.allowed_labels = frozenset(str(item) for item in allowed_labels)


_ATTEMPT_LABELS = (
    "layer",
    "provider",
    "logical_model",
    "model_version",
    "route_id",
    "endpoint_id",
    "outcome",
    "error_kind",
    "termination",
    "usage_source",
    "settlement_status",
    "route_tier",
    "routing_mode",
    "switch_reason",
)
_STREAM_LABELS = (
    "layer",
    "provider",
    "logical_model",
    "route_id",
    "endpoint_id",
    "outcome",
    "termination",
)
_FAILURE_LABELS = _ATTEMPT_LABELS + ("failure_origin",)
_DECISION_LABELS = (
    "layer",
    "stage",
    "result",
    "action",
    "reason_code",
    "provider",
    "model",
    "route_id",
)
_MCP_LABELS = (
    "server",
    "method",
    "traffic_class",
    "transport",
    "protocol_version",
    "direction",
    "outcome",
    "error_class",
)
_TOOL_LABELS = (
    "tool_name",
    "runtime",
    "outcome",
)
_TOOL_FAILURE_LABELS = _TOOL_LABELS + ("error_class",)
_COMMAND_LABELS = (
    "tool_name",
    "runtime",
    "termination",
    "exit_class",
)
_SANDBOX_COMMAND_LABELS = (
    "tool_name",
    "backend",
    "isolation",
    "permission_profile",
    "auto_user_install",
    "isolated",
)
_ENVIRONMENT_LABELS = (
    "backend",
    "action",
    "phase",
    "state",
    "reuse_class",
)
_INFRASTRUCTURE_LABELS = (
    "instance_id",
    "outcome",
)
_OBSERVABILITY_LABELS = ("reason", "kind")
_WORKFLOW_LABELS = ("policy", "outcome")
_WORKFLOW_NODE_LABELS = ("role", "status")
METRIC_DEFINITIONS: Mapping[str, MetricDefinition] = MappingProxyType({
    "krelcode.scheduling.gateway.attempts": MetricDefinition(
        "krelcode.scheduling.gateway.attempts",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.attempt.duration": MetricDefinition(
        "krelcode.scheduling.gateway.attempt.duration",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.ttft": MetricDefinition(
        "krelcode.scheduling.gateway.ttft",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.stage.gateway_pre_upstream": MetricDefinition(
        "krelcode.scheduling.gateway.stage.gateway_pre_upstream",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.stage.upstream_headers_wait": MetricDefinition(
        "krelcode.scheduling.gateway.stage.upstream_headers_wait",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.stage.headers_to_first_byte": MetricDefinition(
        "krelcode.scheduling.gateway.stage.headers_to_first_byte",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.stage.first_byte_to_generation": MetricDefinition(
        "krelcode.scheduling.gateway.stage.first_byte_to_generation",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.stage.generation": MetricDefinition(
        "krelcode.scheduling.gateway.stage.generation",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.stage.post_generation": MetricDefinition(
        "krelcode.scheduling.gateway.stage.post_generation",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.failures": MetricDefinition(
        "krelcode.scheduling.gateway.failures",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_FAILURE_LABELS,
    ),
    "krelcode.scheduling.gateway.decisions": MetricDefinition(
        "krelcode.scheduling.gateway.decisions",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_DECISION_LABELS,
    ),
    "krelcode.execution.mcp.calls": MetricDefinition(
        "krelcode.execution.mcp.calls",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_MCP_LABELS,
    ),
    "krelcode.execution.mcp.call.duration": MetricDefinition(
        "krelcode.execution.mcp.call.duration",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_MCP_LABELS,
    ),
    "krelcode.tool.calls": MetricDefinition(
        "krelcode.tool.calls",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_TOOL_LABELS,
    ),
    "krelcode.tool.duration": MetricDefinition(
        "krelcode.tool.duration",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_TOOL_LABELS,
    ),
    "krelcode.tool.failures": MetricDefinition(
        "krelcode.tool.failures",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_TOOL_FAILURE_LABELS,
    ),
    "krelcode.tool.timeouts": MetricDefinition(
        "krelcode.tool.timeouts",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_TOOL_FAILURE_LABELS,
    ),
    "krelcode.tool.cancellations": MetricDefinition(
        "krelcode.tool.cancellations",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_TOOL_FAILURE_LABELS,
    ),
    "krelcode.tool.command.duration": MetricDefinition(
        "krelcode.tool.command.duration",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_TOOL_LABELS,
    ),
    "krelcode.tool.command.terminations": MetricDefinition(
        "krelcode.tool.command.terminations",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_COMMAND_LABELS,
    ),
    "krelcode.tool.sandbox.commands": MetricDefinition(
        "krelcode.tool.sandbox.commands",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_SANDBOX_COMMAND_LABELS,
    ),
    "krelcode.tool.command.peak_memory": MetricDefinition(
        "krelcode.tool.command.peak_memory",
        MetricKind.HISTOGRAM,
        unit="By",
        allowed_labels=("tool_name", "runtime"),
    ),
    "krelcode.tool.command.peak_cpu": MetricDefinition(
        "krelcode.tool.command.peak_cpu",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=("tool_name", "runtime"),
    ),
    "krelcode.environment.transitions": MetricDefinition(
        "krelcode.environment.transitions",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_ENVIRONMENT_LABELS,
    ),
    "krelcode.environment.stage.duration": MetricDefinition(
        "krelcode.environment.stage.duration",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ENVIRONMENT_LABELS,
    ),
    "krelcode.scheduling.gateway.infrastructure.active_connections": MetricDefinition(
        "krelcode.scheduling.gateway.infrastructure.active_connections",
        MetricKind.HISTOGRAM,
        unit="1",
        allowed_labels=_INFRASTRUCTURE_LABELS,
    ),
    "krelcode.scheduling.gateway.infrastructure.connection_wait": MetricDefinition(
        "krelcode.scheduling.gateway.infrastructure.connection_wait",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_INFRASTRUCTURE_LABELS,
    ),
    "krelcode.scheduling.gateway.infrastructure.requests_running": MetricDefinition(
        "krelcode.scheduling.gateway.infrastructure.requests_running",
        MetricKind.HISTOGRAM,
        unit="1",
        allowed_labels=_INFRASTRUCTURE_LABELS,
    ),
    "krelcode.scheduling.gateway.tpot": MetricDefinition(
        "krelcode.scheduling.gateway.tpot",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.output_tokens_per_second": MetricDefinition(
        "krelcode.scheduling.gateway.output_tokens_per_second",
        MetricKind.HISTOGRAM,
        unit="token/s",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.stream.duration": MetricDefinition(
        "krelcode.scheduling.gateway.stream.duration",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_STREAM_LABELS,
    ),
    "krelcode.scheduling.gateway.stream.idle": MetricDefinition(
        "krelcode.scheduling.gateway.stream.idle",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_STREAM_LABELS,
    ),
    "krelcode.scheduling.gateway.input_tokens": MetricDefinition(
        "krelcode.scheduling.gateway.input_tokens",
        MetricKind.COUNTER,
        unit="token",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.output_tokens": MetricDefinition(
        "krelcode.scheduling.gateway.output_tokens",
        MetricKind.COUNTER,
        unit="token",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.cache_read_tokens": MetricDefinition(
        "krelcode.scheduling.gateway.cache_read_tokens",
        MetricKind.COUNTER,
        unit="token",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.cache_creation_tokens": MetricDefinition(
        "krelcode.scheduling.gateway.cache_creation_tokens",
        MetricKind.COUNTER,
        unit="token",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.settled_cost": MetricDefinition(
        "krelcode.scheduling.gateway.settled_cost",
        MetricKind.COUNTER,
        unit="USD",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.usage_unknown": MetricDefinition(
        "krelcode.scheduling.gateway.usage_unknown",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.unknown_hold": MetricDefinition(
        "krelcode.scheduling.gateway.unknown_hold",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.retry": MetricDefinition(
        "krelcode.scheduling.gateway.retry",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.scheduling.gateway.fallback": MetricDefinition(
        "krelcode.scheduling.gateway.fallback",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_ATTEMPT_LABELS,
    ),
    "krelcode.workflow.join_decisions": MetricDefinition(
        "krelcode.workflow.join_decisions",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_WORKFLOW_LABELS,
    ),
    "krelcode.workflow.branch_cancellations": MetricDefinition(
        "krelcode.workflow.branch_cancellations",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_WORKFLOW_LABELS,
    ),
    "krelcode.workflow.cascade_decisions": MetricDefinition(
        "krelcode.workflow.cascade_decisions",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_WORKFLOW_LABELS,
    ),
    "krelcode.workflow.late_results": MetricDefinition(
        "krelcode.workflow.late_results",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_WORKFLOW_LABELS,
    ),
    "krelcode.workflow.checkpoint_decisions": MetricDefinition(
        "krelcode.workflow.checkpoint_decisions",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_WORKFLOW_LABELS,
    ),
    "krelcode.workflow.node_duration": MetricDefinition(
        "krelcode.workflow.node_duration",
        MetricKind.HISTOGRAM,
        unit="ms",
        allowed_labels=_WORKFLOW_NODE_LABELS,
    ),
    "krelcode.workflow.waiting_transitions": MetricDefinition(
        "krelcode.workflow.waiting_transitions",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_WORKFLOW_NODE_LABELS,
    ),
    "krelcode.workflow.recovery_failures": MetricDefinition(
        "krelcode.workflow.recovery_failures",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_WORKFLOW_NODE_LABELS,
    ),
    "krelcode.workflow.stale_revision_cleanups": MetricDefinition(
        "krelcode.workflow.stale_revision_cleanups",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=("outcome",),
    ),
    "krelcode.workflow.write_conflicts": MetricDefinition(
        "krelcode.workflow.write_conflicts",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=("outcome",),
    ),
    "krelcode.memory.operations.read": MetricDefinition(
        "krelcode.memory.operations.read",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=("outcome",),
    ),
    "krelcode.memory.operations.write": MetricDefinition(
        "krelcode.memory.operations.write",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=("outcome",),
    ),
    "krelcode.memory.operations.delete": MetricDefinition(
        "krelcode.memory.operations.delete",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=("outcome",),
    ),
    "krelcode.memory.operations.failures": MetricDefinition(
        "krelcode.memory.operations.failures",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=("outcome",),
    ),
    "krelcode.memory.health.freshness_age": MetricDefinition(
        "krelcode.memory.health.freshness_age",
        MetricKind.HISTOGRAM,
        unit="s",
        allowed_labels=("scope", "status"),
    ),
    "krelcode.memory.health.retrieval_relevance": MetricDefinition(
        "krelcode.memory.health.retrieval_relevance",
        MetricKind.HISTOGRAM,
        unit="1",
        allowed_labels=("outcome",),
    ),
    "krelcode.memory.health.consistency_conflicts": MetricDefinition(
        "krelcode.memory.health.consistency_conflicts",
        MetricKind.HISTOGRAM,
        unit="1",
        allowed_labels=("scope",),
    ),
    "krelcode.memory.health.audit_snapshots": MetricDefinition(
        "krelcode.memory.health.audit_snapshots",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=("outcome",),
    ),
    "krelcode.observability.events_dropped": MetricDefinition(
        "krelcode.observability.events_dropped",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=_OBSERVABILITY_LABELS,
    ),
    "krelcode.observability.write_failures": MetricDefinition(
        "krelcode.observability.write_failures",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=("kind",),
    ),
    "krelcode.observability.projection_failures": MetricDefinition(
        "krelcode.observability.projection_failures",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=("kind",),
    ),
    "krelcode.observability.sequence_gaps": MetricDefinition(
        "krelcode.observability.sequence_gaps",
        MetricKind.COUNTER,
        unit="1",
        allowed_labels=(),
    ),
})

HIGH_CARDINALITY_LABELS = frozenset({
    "task_id",
    "business_task_id",
    "runtime_execution_id",
    "session_id",
    "turn_id",
    "call_id",
    "attempt_id",
    "step_id",
    "route_decision_id",
    "route_epoch_id",
    "request_id",
    "trace_id",
    "traceparent",
    "tool_call_id",
    "approval_id",
    "action_id",
})

DEFAULT_LATENCY_BUCKETS_MS = (
    25.0, 50.0, 100.0, 250.0, 500.0, 1_000.0,
    2_500.0, 5_000.0, 10_000.0, 30_000.0,
    60_000.0, 120_000.0, 300_000.0,
)

DEFAULT_OUTPUT_RATE_BUCKETS = (
    0.1, 0.25, 0.5, 1.0, 2.0, 5.0,
    10.0, 20.0, 50.0, 100.0, 200.0,
)

DEFAULT_COUNT_BUCKETS = (
    0.0, 1.0, 2.0, 5.0, 10.0, 20.0, 50.0, 100.0, 500.0, 1_000.0,
)


class MetricValidationError(ValueError):
    """A metric name, value or label violates the bounded contract."""


@dataclass(frozen=True)
class MetricObservation:
    name: str
    value: float
    labels: Mapping[str, str] = field(default_factory=dict)
    buckets: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        name = str(self.name or "").strip()
        definition = METRIC_DEFINITIONS.get(name)
        if definition is None:
            raise MetricValidationError(f"未注册的指标: {name}")
        labels = {
            str(key): str(value)
            for key, value in self.labels.items()
            if str(value) != ""
        }
        rejected = set(labels) - definition.allowed_labels
        if rejected:
            raise MetricValidationError(
                f"{name} 不允许标签: {', '.join(sorted(rejected))}")
        for key, label_value in labels.items():
            if key in HIGH_CARDINALITY_LABELS:
                raise MetricValidationError(
                    f"{name} 禁止高基数标签: {key}")
            if (
                len(label_value) > 160
                or "\x00" in label_value
                or "\n" in label_value
            ):
                raise MetricValidationError(
                    f"{name} 标签 {key} 值不安全或过长")
        numeric_value = float(self.value)
        if not math.isfinite(numeric_value):
            raise MetricValidationError(f"{name} 值必须有限")
        if definition.kind is MetricKind.COUNTER and numeric_value < 0:
            raise MetricValidationError(
                f"counter {name} 不接受负数；重置应使用增量事件")
        buckets = tuple(sorted(float(item) for item in self.buckets))
        if definition.kind is MetricKind.HISTOGRAM and not buckets:
            raise MetricValidationError(
                f"histogram {name} 必须声明固定桶")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "value", numeric_value)
        object.__setattr__(self, "labels", MappingProxyType(labels))
        object.__setattr__(self, "buckets", buckets)

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "value": self.value,
            "labels": dict(self.labels),
            "buckets": list(self.buckets),
        }


class MetricExporterPort(Protocol):
    def export(self, observation: MetricObservation) -> None: ...


@dataclass(frozen=True)
class HistogramSnapshot:
    boundaries: tuple[float, ...]
    bucket_counts: tuple[int, ...]
    count: int
    total: float

    def __post_init__(self) -> None:
        boundaries = tuple(float(item) for item in self.boundaries)
        counts = tuple(max(0, int(item)) for item in self.bucket_counts)
        if len(counts) != len(boundaries) + 1:
            raise ValueError(
                "HistogramSnapshot bucket_counts 必须比 boundaries 多 1")
        if sum(counts) != max(0, int(self.count)):
            raise ValueError("HistogramSnapshot count 与桶计数不一致")
        object.__setattr__(self, "boundaries", boundaries)
        object.__setattr__(self, "bucket_counts", counts)
        object.__setattr__(self, "count", max(0, int(self.count)))
        object.__setattr__(self, "total", float(self.total))

    def quantile(self, fraction: float) -> float | None:
        return histogram_quantile(self, fraction)

    def to_dict(self) -> dict[str, object]:
        return {
            "boundaries": list(self.boundaries),
            "bucket_counts": list(self.bucket_counts),
            "count": self.count,
            "total": self.total,
        }


def histogram_quantile(
    snapshot: HistogramSnapshot,
    fraction: float,
) -> float | None:
    if snapshot.count <= 0:
        return None
    selected = min(1.0, max(0.0, float(fraction)))
    if selected == 0:
        return 0.0
    target = math.ceil(selected * snapshot.count)
    cumulative = 0
    for bound, count in zip(
        snapshot.boundaries, snapshot.bucket_counts[:-1]
    ):
        cumulative += count
        if cumulative >= target:
            return bound
    return None


class LogSeverity(str, Enum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


_SEVERITY_RANK = {
    LogSeverity.DEBUG: 0,
    LogSeverity.INFO: 1,
    LogSeverity.WARNING: 2,
    LogSeverity.ERROR: 3,
    LogSeverity.CRITICAL: 4,
}
_SEVERITY_NUMBER = {
    LogSeverity.DEBUG: 5,
    LogSeverity.INFO: 9,
    LogSeverity.WARNING: 13,
    LogSeverity.ERROR: 17,
    LogSeverity.CRITICAL: 21,
}


def parse_log_severity(value: object, default: LogSeverity = LogSeverity.INFO) -> LogSeverity:
    if isinstance(value, LogSeverity):
        return value
    text = str(value or "").strip().lower()
    aliases = {
        "debug": LogSeverity.DEBUG,
        "info": LogSeverity.INFO,
        "warning": LogSeverity.WARNING,
        "warn": LogSeverity.WARNING,
        "error": LogSeverity.ERROR,
        "critical": LogSeverity.CRITICAL,
        "fatal": LogSeverity.CRITICAL,
    }
    return aliases.get(text, default)


def severity_rank(value: LogSeverity | str) -> int:
    return _SEVERITY_RANK[parse_log_severity(value)]


@dataclass(frozen=True)
class LogRecord:
    timestamp: float
    severity: LogSeverity | str
    message: str
    logger: str = ""
    source: str = ""
    run_id: str = ""
    trace_id: str = ""
    span_id: str = ""
    task_id: str = ""
    agent_id: str = ""
    step: int = 0
    attributes: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "severity", parse_log_severity(self.severity))
        for name in (
            "message", "logger", "source", "run_id", "trace_id",
            "span_id", "task_id", "agent_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "timestamp", max(0.0, float(self.timestamp or 0.0)))
        object.__setattr__(self, "step", max(0, int(self.step or 0)))
        object.__setattr__(
            self, "attributes", MappingProxyType(dict(self.attributes)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def severity_number(self) -> int:
        return _SEVERITY_NUMBER[LogSeverity(self.severity)]

    @property
    def rank(self) -> int:
        return _SEVERITY_RANK[LogSeverity(self.severity)]

    def to_dict(self) -> dict[str, object]:
        return {
            "timestamp": self.timestamp,
            "severity": LogSeverity(self.severity).value,
            "severity_number": self.severity_number,
            "message": self.message,
            "logger": self.logger,
            "source": self.source,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "step": self.step,
            "attributes": dict(self.attributes),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "LogRecord":
        attributes = raw.get("attributes")
        metadata = raw.get("metadata")
        return cls(
            timestamp=float(str(raw.get("timestamp") or 0.0)),
            severity=str(raw.get("severity") or "info"),
            message=str(raw.get("message") or ""),
            logger=str(raw.get("logger") or ""),
            source=str(raw.get("source") or ""),
            run_id=str(raw.get("run_id") or ""),
            trace_id=str(raw.get("trace_id") or ""),
            span_id=str(raw.get("span_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            step=int(str(raw.get("step") or 0)),
            attributes=(
                dict(attributes) if isinstance(attributes, Mapping) else {}),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


def validate_metric_label_names(labels: Sequence[str]) -> None:
    invalid = sorted(
        set(labels).intersection(HIGH_CARDINALITY_LABELS))
    if invalid:
        raise MetricValidationError(
            "禁止高基数指标标签: " + ", ".join(invalid))


__all__ = [
    "DEFAULT_LATENCY_BUCKETS_MS",
    "DEFAULT_COUNT_BUCKETS",
    "DEFAULT_OUTPUT_RATE_BUCKETS",
    "HIGH_CARDINALITY_LABELS",
    "HistogramSnapshot",
    "LogRecord",
    "LogSeverity",
    "METRIC_DEFINITIONS",
    "MetricDefinition",
    "MetricExporterPort",
    "MetricKind",
    "MetricObservation",
    "MetricValidationError",
    "histogram_quantile",
    "parse_log_severity",
    "severity_rank",
    "validate_metric_label_names",
]
