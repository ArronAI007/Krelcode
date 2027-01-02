"""Read-only execution health and efficiency projections."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional

from .outcome import OutcomeBreakdown, OutcomeEvaluationReport
from .task_observability import TaskRuntimeMetrics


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
    role: str = ""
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
            "role": self.role,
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
            "view": {"view_kind": "derived", "schema_version": "execution-health-v1", "source": "agent_semantic_trace", "canonical_source": "observability_events", "derived": True, "lossy": False, "authoritative": False, "truncated": False, "event_cursor": 0, "event_count": self.span_count, "filters": {}},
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
    breakdowns: Mapping[
        str, tuple[OutcomeBreakdown, ...]] = field(default_factory=dict)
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
            self,
            "breakdowns",
            MappingProxyType({
                str(dimension): tuple(items)
                for dimension, items in self.breakdowns.items()
            }),
        )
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
            "breakdowns": {
                dimension: [item.to_dict() for item in items]
                for dimension, items in self.breakdowns.items()
            },
            "metadata": dict(self.metadata),
        }


def _threshold_value(
    thresholds: object | None,
    name: str,
    default: float,
) -> float:
    if thresholds is None:
        return default
    if isinstance(thresholds, Mapping):
        raw = thresholds.get(name, default)
    else:
        raw = getattr(thresholds, name, default)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return default
    return float(raw)


_RELIABILITY_WEIGHTS = {
    "success": 0.30,
    "acceptance": 0.15,
    "rework": 0.10,
    "error": 0.15,
    "latency": 0.15,
    "cost": 0.10,
    "stability": 0.05,
}


def _reliability_min_dimension(
    name: str,
    observed: float,
    target: float,
    detail: str,
) -> ReliabilityDimension:
    if target <= 0:
        score = 100.0
    else:
        score = min(100.0, 100.0 * observed / target)
    passed = observed >= target
    return ReliabilityDimension(
        name=name,
        score=score,
        weight=_RELIABILITY_WEIGHTS[name],
        status="pass" if passed else "fail",
        observed=round(observed, 6),
        target=target,
        detail=detail,
    )


def _reliability_max_dimension(
    name: str,
    observed: float,
    limit: float,
    detail: str,
) -> ReliabilityDimension:
    if observed <= limit:
        score = 100.0
    elif limit <= 0 or observed <= 0:
        score = 0.0
    else:
        score = max(0.0, 100.0 * limit / observed)
    passed = observed <= limit
    return ReliabilityDimension(
        name=name,
        score=score,
        weight=_RELIABILITY_WEIGHTS[name],
        status="pass" if passed else "fail",
        observed=round(observed, 6),
        target=limit,
        detail=detail,
    )


def _reliability_grade(score: float | None, sufficient: bool) -> ReliabilityGrade:
    if not sufficient or score is None:
        return ReliabilityGrade.INSUFFICIENT
    if score >= 90.0:
        return ReliabilityGrade.EXCELLENT
    if score >= 75.0:
        return ReliabilityGrade.GOOD
    if score >= 60.0:
        return ReliabilityGrade.FAIR
    return ReliabilityGrade.POOR


def build_agent_reliability_report(
    report: OutcomeEvaluationReport,
    *,
    thresholds: object | None = None,
    execution_health: ExecutionHealthReport | None = None,
    task_metrics: TaskRuntimeMetrics | None = None,
) -> AgentReliabilityReport:
    """Project outcome, execution and task evidence into one reliability scorecard."""
    min_samples = max(1, int(_threshold_value(
        thresholds, "min_samples", 1.0)))
    min_success = _threshold_value(
        thresholds, "min_success_rate", 0.8)
    min_acceptance = _threshold_value(
        thresholds, "min_user_acceptance_rate", 0.7)
    max_rework = _threshold_value(
        thresholds, "max_rework_rate", 0.2)
    max_error = _threshold_value(
        thresholds, "max_error_rate", 0.1)
    max_latency = _threshold_value(
        thresholds, "max_p95_latency_ms", 120_000.0)
    max_cost = _threshold_value(
        thresholds, "max_average_cost_usd", 5.0)
    sufficient = report.total >= min_samples
    dimensions = [
        _reliability_min_dimension(
            "success", report.success_rate, min_success,
            "production outcome success rate vs SLO target"),
        _reliability_min_dimension(
            "acceptance", report.user_acceptance_rate, min_acceptance,
            "user acceptance rate vs SLO target"),
        _reliability_max_dimension(
            "rework", report.rework_rate, max_rework,
            "rework rate vs SLO ceiling"),
        _reliability_max_dimension(
            "error", report.error_rate, max_error,
            "runtime error rate vs SLO ceiling"),
        _reliability_max_dimension(
            "latency", report.p95_latency_ms, max_latency,
            "p95 latency ms vs SLO ceiling"),
        _reliability_max_dimension(
            "cost", report.average_cost_usd, max_cost,
            "average cost usd vs SLO ceiling"),
    ]
    stability_score: float | None = None
    stability_target = 0.95
    stability_status = "insufficient"
    stability_observed: object = None
    if task_metrics is not None:
        terminal = task_metrics.completed_tasks + task_metrics.failed_tasks
        if terminal > 0:
            ratio = task_metrics.completed_tasks / terminal
            stability_observed = round(ratio, 6)
            stability_status = "pass" if ratio >= stability_target else "fail"
            stability_score = min(100.0, 100.0 * ratio / stability_target)
    dimensions.append(ReliabilityDimension(
        name="stability",
        score=stability_score,
        weight=_RELIABILITY_WEIGHTS["stability"],
        status=stability_status,
        observed=stability_observed,
        target=stability_target,
        detail="completed task ratio across terminal runtime tasks",
    ))
    alerts: list[str] = []
    if not sufficient:
        alerts.append(
            "warning:insufficient_samples:"
            f"{report.total} < {min_samples}")
    for item in dimensions:
        if item.status != "fail":
            continue
        severity = (
            "critical" if item.name in {"success", "error"} else "warning")
        alerts.append(
            f"{severity}:reliability_{item.name}:"
            f"{item.observed} vs {item.target}")
    if execution_health is not None:
        first_failure = execution_health.result.first_failure
        if (
            first_failure is not None
            and execution_health.result.business_accepted is not True
        ):
            alerts.append(
                "warning:first_failure:"
                f"{first_failure.kind}:"
                f"{first_failure.error_kind or first_failure.status}")
        if execution_health.result.runtime_status in {
            "failed", "cancelled", "timed_out", "timeout",
        }:
            alerts.append(
                f"warning:runtime_status:"
                f"{execution_health.result.runtime_status}")
        repeated = execution_health.efficiency.repeated_failure_count
        if repeated > 0:
            alerts.append(f"warning:repeated_failures:{repeated}")
    if task_metrics is not None:
        if task_metrics.expired_leases > 0:
            alerts.append(
                f"critical:expired_leases:{task_metrics.expired_leases}")
        if task_metrics.long_waiting_tasks > 0:
            alerts.append(
                f"warning:long_waiting_tasks:"
                f"{task_metrics.long_waiting_tasks}")
        if task_metrics.failed_tasks > 0 and task_metrics.completed_tasks == 0:
            alerts.append(f"warning:task_failures:{task_metrics.failed_tasks}")
    scored = [
        item for item in dimensions
        if item.score is not None and item.weight > 0.0
    ]
    overall_score: float | None = None
    if sufficient and scored:
        total_weight = sum(item.weight for item in scored)
        overall_score = sum(
            float(item.score or 0.0) * item.weight for item in scored
        ) / total_weight
        if any(alert.startswith("critical:") for alert in alerts):
            overall_score = min(overall_score, 59.0)
    grade = _reliability_grade(overall_score, sufficient)
    evidence: dict[str, object] = {
        "outcomes": report.to_dict(),
        "execution_health": (
            execution_health.to_dict()
            if execution_health is not None else None),
        "task_metrics": (
            task_metrics.to_dict() if task_metrics is not None else None),
    }
    return AgentReliabilityReport(
        overall_score=overall_score,
        grade=grade,
        sufficient=sufficient,
        sample_size=report.total,
        min_samples=min_samples,
        dimensions=tuple(dimensions),
        alerts=tuple(alerts),
        evidence=evidence,
        breakdowns=report.breakdowns,
        metadata={
            "formula": "weighted_thresholded_dimensions",
            "weights": dict(_RELIABILITY_WEIGHTS),
            "thresholds": {
                "min_samples": min_samples,
                "min_success_rate": min_success,
                "min_user_acceptance_rate": min_acceptance,
                "max_rework_rate": max_rework,
                "max_error_rate": max_error,
                "max_p95_latency_ms": max_latency,
                "max_average_cost_usd": max_cost,
            },
            "grade_bands": {
                "excellent": 90.0,
                "good": 75.0,
                "fair": 60.0,
            },
            "fail_closed_when_insufficient": True,
            "critical_alert_score_cap": 59.0,
        },
    )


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
