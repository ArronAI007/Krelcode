"""Read-only execution health and efficiency projections."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional


def _text(value: object) -> str:
    return str(value or "").strip()


def _nonnegative_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return max(0.0, float(str(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _nonnegative_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class ExecutionSpanRef:
    span_id: str
    parent_span_id: str = ""
    kind: str = ""
    name: str = ""
    status: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "kind": self.kind,
            "name": self.name,
            "status": self.status,
        }


@dataclass(frozen=True)
class ExecutionKindHealth:
    kind: str
    span_count: int = 0
    succeeded_count: int = 0
    failed_count: int = 0
    denied_count: int = 0
    interrupted_count: int = 0
    cancelled_count: int = 0
    waiting_count: int = 0
    started_count: int = 0
    unknown_count: int = 0
    timeout_count: int = 0
    duration_p50_ms: float | None = None
    duration_p95_ms: float | None = None
    duration_p99_ms: float | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "span_count": self.span_count,
            "succeeded_count": self.succeeded_count,
            "failed_count": self.failed_count,
            "denied_count": self.denied_count,
            "interrupted_count": self.interrupted_count,
            "cancelled_count": self.cancelled_count,
            "waiting_count": self.waiting_count,
            "started_count": self.started_count,
            "unknown_count": self.unknown_count,
            "timeout_count": self.timeout_count,
            "failure_rate": (
                self.failed_count / self.span_count
                if self.span_count else None
            ),
            "denied_rate": (
                self.denied_count / self.span_count
                if self.span_count else None
            ),
            "duration_p50_ms": self.duration_p50_ms,
            "duration_p95_ms": self.duration_p95_ms,
            "duration_p99_ms": self.duration_p99_ms,
        }


@dataclass(frozen=True)
class ExecutionFailure:
    span_id: str
    kind: str
    name: str
    status: str
    error_kind: str = ""
    failure_origin: str = ""
    is_timeout: bool = False
    occurred_at: float = 0.0
    propagation: tuple[ExecutionSpanRef, ...] = ()
    continued_after_failure: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "kind": self.kind,
            "name": self.name,
            "status": self.status,
            "error_kind": self.error_kind,
            "failure_origin": self.failure_origin,
            "is_timeout": self.is_timeout,
            "occurred_at": self.occurred_at,
            "propagation": [item.to_dict() for item in self.propagation],
            "continued_after_failure": self.continued_after_failure,
        }


@dataclass(frozen=True)
class ExecutionResult:
    runtime_status: str = "unknown"
    business_status: str = ""
    business_accepted: bool | None = None
    outcome_id: str = ""
    first_failure: ExecutionFailure | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "runtime_status": self.runtime_status,
            "business_status": self.business_status,
            "business_accepted": self.business_accepted,
            "outcome_id": self.outcome_id,
            "first_failure": (
                self.first_failure.to_dict()
                if self.first_failure is not None else None
            ),
        }


@dataclass(frozen=True)
class ExecutionLatency:
    request_ms: float | None = None
    first_visible_progress_ms: float | None = None
    first_substantive_output_ms: float | None = None
    model_ttft_ms: float | None = None
    visible_after_model_ttft_ms: float | None = None
    visibility_basis: str = "unknown"

    def to_dict(self) -> dict[str, object]:
        return {
            "request_ms": self.request_ms,
            "first_visible_progress_ms": self.first_visible_progress_ms,
            "first_substantive_output_ms": self.first_substantive_output_ms,
            "model_ttft_ms": self.model_ttft_ms,
            "visible_after_model_ttft_ms": self.visible_after_model_ttft_ms,
            "visibility_basis": self.visibility_basis,
        }


@dataclass(frozen=True)
class ModelAttemptPerformance:
    call_id: str
    attempt_id: str
    provider: str = ""
    model: str = ""
    ttft_ms: float | None = None
    generation_duration_ms: float | None = None
    tpot_ms: float | None = None
    output_tokens_per_second: float | None = None
    output_tokens: int = 0
    provider_request_id: str = ""
    upstream_http_status: int = 0
    failure_origin: str = ""
    basis: str = "unknown"

    def to_dict(self) -> dict[str, object]:
        return {
            "call_id": self.call_id,
            "attempt_id": self.attempt_id,
            "provider": self.provider,
            "model": self.model,
            "ttft_ms": self.ttft_ms,
            "generation_duration_ms": self.generation_duration_ms,
            "tpot_ms": self.tpot_ms,
            "output_tokens_per_second": self.output_tokens_per_second,
            "output_tokens": self.output_tokens,
            "provider_request_id": self.provider_request_id,
            "upstream_http_status": self.upstream_http_status,
            "failure_origin": self.failure_origin,
            "basis": self.basis,
        }


@dataclass(frozen=True)
class ModelPerformance:
    attempt_count: int = 0
    ttft_p50_ms: float | None = None
    tpot_p50_ms: float | None = None
    output_tokens_per_second_p50: float | None = None
    attempts: tuple[ModelAttemptPerformance, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "attempt_count": self.attempt_count,
            "ttft_p50_ms": self.ttft_p50_ms,
            "tpot_p50_ms": self.tpot_p50_ms,
            "output_tokens_per_second_p50": (
                self.output_tokens_per_second_p50),
            "attempts": [item.to_dict() for item in self.attempts],
        }


@dataclass(frozen=True)
class UsageProjection:
    scope: str
    owner_id: str = ""
    owner_name: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    total_tokens: int = 0
    actual_cost_usd: float = 0.0
    attempt_count: int = 0
    usage_known_attempts: int = 0
    cost_known_attempts: int = 0
    complete: bool = False
    attempt_ids: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope", _text(self.scope))
        object.__setattr__(self, "owner_id", _text(self.owner_id))
        object.__setattr__(self, "owner_name", _text(self.owner_name))
        for name in (
            "input_tokens", "output_tokens", "cache_read_tokens",
            "cache_creation_tokens", "total_tokens", "attempt_count",
            "usage_known_attempts", "cost_known_attempts",
        ):
            object.__setattr__(
                self, name, _nonnegative_int(getattr(self, name)))
        object.__setattr__(
            self, "actual_cost_usd",
            _nonnegative_float(self.actual_cost_usd))
        object.__setattr__(self, "complete", bool(self.complete))
        object.__setattr__(
            self, "attempt_ids",
            tuple(dict.fromkeys(
                _text(item) for item in self.attempt_ids if _text(item))))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "owner_id": self.owner_id,
            "owner_name": self.owner_name,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "total_tokens": self.total_tokens,
            "actual_cost_usd": self.actual_cost_usd,
            "attempt_count": self.attempt_count,
            "usage_known_attempts": self.usage_known_attempts,
            "cost_known_attempts": self.cost_known_attempts,
            "complete": self.complete,
            "attempt_ids": list(self.attempt_ids),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ExecutionEfficiency:
    step_count: int = 0
    llm_attempt_count: int = 0
    tool_call_count: int = 0
    retrieval_count: int = 0
    memory_count: int = 0
    compaction_count: int = 0
    hitl_count: int = 0
    guardrail_denial_count: int = 0
    interrupt_count: int = 0
    llm_retry_count: int = 0
    llm_fallback_count: int = 0
    tool_failure_count: int = 0
    duplicate_tool_call_count: int = 0
    repeated_failure_count: int = 0
    approval_wait_ms: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "step_count": self.step_count,
            "llm_attempt_count": self.llm_attempt_count,
            "tool_call_count": self.tool_call_count,
            "retrieval_count": self.retrieval_count,
            "memory_count": self.memory_count,
            "compaction_count": self.compaction_count,
            "hitl_count": self.hitl_count,
            "guardrail_denial_count": self.guardrail_denial_count,
            "interrupt_count": self.interrupt_count,
            "llm_retry_count": self.llm_retry_count,
            "llm_fallback_count": self.llm_fallback_count,
            "tool_failure_count": self.tool_failure_count,
            "duplicate_tool_call_count": self.duplicate_tool_call_count,
            "repeated_failure_count": self.repeated_failure_count,
            "approval_wait_ms": self.approval_wait_ms,
        }


@dataclass(frozen=True)
class VisibleOutputObservation:
    kind: str
    observed_at: float
    event_id: str = ""
    sequence: int = 0
    source: str = "webui"

    def __post_init__(self) -> None:
        kind = _text(self.kind)
        if kind not in {"progress", "substantive"}:
            raise ValueError(
                "visible output kind 必须是 progress 或 substantive")
        observed_at = _nonnegative_float(self.observed_at)
        if observed_at <= 0:
            raise ValueError("visible output observed_at 必须大于 0")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "observed_at", observed_at)
        object.__setattr__(self, "event_id", _text(self.event_id))
        object.__setattr__(
            self, "sequence", _nonnegative_int(self.sequence))
        object.__setattr__(self, "source", _text(self.source) or "webui")

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "observed_at": self.observed_at,
            "event_id": self.event_id,
            "sequence": self.sequence,
            "source": self.source,
        }


@dataclass(frozen=True)
class ExecutionHealthReport:
    run_id: str
    trace_id: str
    session_id: str = ""
    span_count: int = 0
    kind_health: tuple[ExecutionKindHealth, ...] = ()
    result: ExecutionResult = field(default_factory=ExecutionResult)
    latency: ExecutionLatency = field(default_factory=ExecutionLatency)
    model_performance: ModelPerformance = field(
        default_factory=ModelPerformance)
    usage: UsageProjection = field(
        default_factory=lambda: UsageProjection(scope="run"))
    agent_usage: tuple[UsageProjection, ...] = ()
    session_usage: UsageProjection | None = None
    efficiency: ExecutionEfficiency = field(
        default_factory=ExecutionEfficiency)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _text(self.run_id))
        object.__setattr__(self, "trace_id", _text(self.trace_id))
        object.__setattr__(self, "session_id", _text(self.session_id))
        object.__setattr__(
            self, "span_count", _nonnegative_int(self.span_count))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "session_id": self.session_id,
            "span_count": self.span_count,
            "kind_health": [item.to_dict() for item in self.kind_health],
            "result": self.result.to_dict(),
            "latency": self.latency.to_dict(),
            "model_performance": self.model_performance.to_dict(),
            "usage": self.usage.to_dict(),
            "agent_usage": [item.to_dict() for item in self.agent_usage],
            "session_usage": (
                self.session_usage.to_dict()
                if self.session_usage is not None else None
            ),
            "efficiency": self.efficiency.to_dict(),
            "metadata": dict(self.metadata),
        }


class ReliabilityGrade(str, Enum):
    EXCELLENT = "excellent"
    GOOD = "good"
    FAIR = "fair"
    POOR = "poor"
    INSUFFICIENT = "insufficient"


@dataclass(frozen=True)
class ReliabilityDimension:
    name: str
    score: Optional[float] = None
    weight: float = 0.0
    status: str = "insufficient"
    observed: object = None
    target: object = None
    detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _text(self.name))
        if self.score is None:
            score = None
        else:
            score = max(0.0, min(100.0, _nonnegative_float(self.score)))
        object.__setattr__(self, "score", score)
        object.__setattr__(
            self, "weight", max(0.0, _nonnegative_float(self.weight)))
        status = _text(self.status) or "insufficient"
        if status not in {"pass", "warn", "fail", "insufficient"}:
            status = "insufficient"
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "detail", _text(self.detail))

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "score": self.score,
            "weight": self.weight,
            "status": self.status,
            "observed": self.observed,
            "target": self.target,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class AgentReliabilityReport:
    overall_score: Optional[float] = None
    grade: ReliabilityGrade | str = ReliabilityGrade.INSUFFICIENT
    sufficient: bool = False
    sample_size: int = 0
    min_samples: int = 1
    dimensions: tuple[ReliabilityDimension, ...] = ()
    alerts: tuple[str, ...] = ()
    evidence: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.overall_score is None:
            score = None
        else:
            score = max(
                0.0, min(100.0, _nonnegative_float(self.overall_score)))
        object.__setattr__(self, "overall_score", score)
        object.__setattr__(self, "grade", ReliabilityGrade(self.grade))
        object.__setattr__(self, "sufficient", bool(self.sufficient))
        object.__setattr__(
            self, "sample_size", _nonnegative_int(self.sample_size))
        object.__setattr__(
            self, "min_samples", max(1, _nonnegative_int(self.min_samples)))
        object.__setattr__(
            self, "dimensions", tuple(self.dimensions))
        object.__setattr__(
            self, "alerts",
            tuple(_text(item) for item in self.alerts if _text(item)))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def healthy(self) -> bool:
        return (
            self.sufficient
            and self.overall_score is not None
            and self.overall_score >= 60.0
            and not any(item.startswith("critical:") for item in self.alerts)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "overall_score": self.overall_score,
            "grade": ReliabilityGrade(self.grade).value,
            "healthy": self.healthy,
            "sufficient": self.sufficient,
            "sample_size": self.sample_size,
            "min_samples": self.min_samples,
            "dimensions": [item.to_dict() for item in self.dimensions],
            "alerts": list(self.alerts),
            "evidence": dict(self.evidence),
            "metadata": dict(self.metadata),
        }


__all__ = [
    "AgentReliabilityReport",
    "ExecutionEfficiency",
    "ExecutionFailure",
    "ExecutionHealthReport",
    "ExecutionKindHealth",
    "ExecutionLatency",
    "ExecutionResult",
    "ExecutionSpanRef",
    "ModelAttemptPerformance",
    "ModelPerformance",
    "ReliabilityDimension",
    "ReliabilityGrade",
    "UsageProjection",
    "VisibleOutputObservation",
]
