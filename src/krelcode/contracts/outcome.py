"""Business outcomes, user feedback and production evaluation reports."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .evaluation_bundle import EvaluationProvenance


class OutcomeStatus(str, Enum):
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"
    REWORK = "rework"
    PENDING = "pending"


class OutcomeSource(str, Enum):
    USER = "user"
    BUSINESS_SYSTEM = "business_system"
    TICKET = "ticket"
    CI = "ci"
    INCIDENT = "incident"
    MANUAL = "manual"


class OutcomeUseContext(str, Enum):
    DIAGNOSTIC = "diagnostic"
    RELEASE_GATE = "release_gate"
    COST_ACCEPTANCE = "cost_acceptance"
    BUSINESS_ACCEPTANCE = "business_acceptance"


class OutcomeAdmissionStatus(str, Enum):
    CANDIDATE = "candidate"
    ACCEPTED = "accepted"


class FeedbackSentiment(str, Enum):
    POSITIVE = "positive"
    NEUTRAL = "neutral"
    NEGATIVE = "negative"


@dataclass(frozen=True)
class UserFeedback:
    accepted: bool
    rating: int = 0
    sentiment: FeedbackSentiment | str = FeedbackSentiment.NEUTRAL
    comment: str = ""
    actor: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "accepted", bool(self.accepted))
        object.__setattr__(
            self, "rating", min(5, max(0, int(self.rating))))
        object.__setattr__(
            self, "sentiment", FeedbackSentiment(self.sentiment))
        for name in ("comment", "actor"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "accepted": self.accepted,
            "rating": self.rating,
            "sentiment": FeedbackSentiment(self.sentiment).value,
            "comment": self.comment,
            "actor": self.actor,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "UserFeedback":
        metadata = raw.get("metadata")
        return cls(
            accepted=bool(raw.get("accepted", False)),
            rating=int(str(raw.get("rating") or 0)),
            sentiment=str(raw.get("sentiment") or "neutral"),
            comment=str(raw.get("comment") or ""),
            actor=str(raw.get("actor") or ""),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class BusinessOutcome:
    trace_id: str
    task_id: str
    status: OutcomeStatus | str
    source: OutcomeSource | str
    outcome_id: str = ""
    user_feedback: UserFeedback | None = None
    artifact_ids: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    acceptance_result_digest: str = ""
    verifier_id: str = ""
    authority_ref: str = ""
    authority_decision_id: str = ""
    authority_subject_id: str = ""
    use_context: OutcomeUseContext | str = OutcomeUseContext.DIAGNOSTIC
    admission_status: OutcomeAdmissionStatus | str = (
        OutcomeAdmissionStatus.CANDIDATE)
    admission_reason: str = ""
    agent_release_id: str = ""
    release_batch_id: str = ""
    release_stage: str = ""
    routing_rule_id: str = ""
    routing_plan_id: str = ""
    routing_plan_version: str = ""
    route_decision_id: str = ""
    route_epoch_id: str = ""
    task_family: str = ""
    release_assignment_digest: str = ""
    release_assignment_source: str = ""
    model: str = ""
    provider: str = ""
    agent_id: str = ""
    agent_role: str = ""
    metrics: Mapping[str, float] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)
    recorded_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "trace_id",
            "task_id",
            
            "agent_release_id",
            "release_batch_id",
            "release_stage",
            "routing_rule_id",
            "routing_plan_id",
            "routing_plan_version",
            "route_decision_id",
            "route_epoch_id",
            "task_family",
            "release_assignment_digest",
            "release_assignment_source",
            "model",
            "provider",
            "agent_id",
            "agent_role",
            "acceptance_result_digest",
            "verifier_id",
            "authority_ref",
            "authority_decision_id",
            "authority_subject_id",
            "admission_reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.trace_id and not self.task_id:
            raise ValueError("BusinessOutcome 需要 trace_id 或 task_id")
        object.__setattr__(self, "status", OutcomeStatus(self.status))
        object.__setattr__(self, "source", OutcomeSource(self.source))
        object.__setattr__(
            self, "use_context", OutcomeUseContext(self.use_context))
        object.__setattr__(
            self,
            "admission_status",
            OutcomeAdmissionStatus(self.admission_status),
        )
        object.__setattr__(
            self,
            "outcome_id",
            str(self.outcome_id or f"outcome-{uuid.uuid4().hex[:16]}"),
        )
        object.__setattr__(
            self, "artifact_ids",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.artifact_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "evidence_refs",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.evidence_refs
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self,
            "metrics",
            MappingProxyType({
                str(key): float(value)
                for key, value in self.metrics.items()
            }),
        )
        metadata = dict(self.metadata)
        for name in ("provider", "agent_id", "agent_role"):
            if getattr(self, name):
                continue
            fallback = metadata.get(name)
            if isinstance(fallback, str) and fallback.strip():
                object.__setattr__(self, name, fallback.strip())
        object.__setattr__(self, "metadata", MappingProxyType(metadata))
        object.__setattr__(
            self, "recorded_at", max(0.0, float(self.recorded_at)))

    @property
    def succeeded(self) -> bool:
        return OutcomeStatus(self.status) is OutcomeStatus.SUCCESS

    @property
    def authority_required(self) -> bool:
        return (
            OutcomeSource(self.source) is OutcomeSource.MANUAL
            or OutcomeUseContext(self.use_context)
            is not OutcomeUseContext.DIAGNOSTIC
        )

    @property
    def accepted_for_use(self) -> bool:
        return (
            OutcomeAdmissionStatus(self.admission_status)
            is OutcomeAdmissionStatus.ACCEPTED
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "outcome_id": self.outcome_id,
            "trace_id": self.trace_id,
            "task_id": self.task_id,
            "status": OutcomeStatus(self.status).value,
            "source": OutcomeSource(self.source).value,
            "user_feedback": (
                self.user_feedback.to_dict()
                if self.user_feedback is not None else None
            ),
            "artifact_ids": list(self.artifact_ids),
            "evidence_refs": list(self.evidence_refs),
            "acceptance_result_digest": self.acceptance_result_digest,
            "verifier_id": self.verifier_id,
            "authority_ref": self.authority_ref,
            "authority_decision_id": self.authority_decision_id,
            "authority_subject_id": self.authority_subject_id,
            "use_context": OutcomeUseContext(self.use_context).value,
            "admission_status": OutcomeAdmissionStatus(
                self.admission_status).value,
            "admission_reason": self.admission_reason,
            "agent_release_id": self.agent_release_id,
            "release_batch_id": self.release_batch_id,
            "release_stage": self.release_stage,
            "routing_rule_id": self.routing_rule_id,
            "routing_plan_id": self.routing_plan_id,
            "routing_plan_version": self.routing_plan_version,
            "route_decision_id": self.route_decision_id,
            "route_epoch_id": self.route_epoch_id,
            "task_family": self.task_family,
            "release_assignment_digest": self.release_assignment_digest,
            "release_assignment_source": self.release_assignment_source,
            "model": self.model,
            "provider": self.provider,
            "agent_id": self.agent_id,
            "agent_role": self.agent_role,
            "metrics": dict(self.metrics),
            "metadata": dict(self.metadata),
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "BusinessOutcome":
        feedback = raw.get("user_feedback")
        artifacts = raw.get("artifact_ids")
        evidence_refs = raw.get("evidence_refs")
        metrics = raw.get("metrics")
        metadata = raw.get("metadata")
        return cls(
            outcome_id=str(raw.get("outcome_id") or ""),
            trace_id=str(raw.get("trace_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            status=str(raw.get("status") or "pending"),
            source=str(raw.get("source") or "manual"),
            user_feedback=(
                UserFeedback.from_mapping(feedback)
                if isinstance(feedback, Mapping) else None
            ),
            artifact_ids=(
                tuple(str(item) for item in artifacts)
                if isinstance(artifacts, (list, tuple)) else ()
            ),
            evidence_refs=tuple(
                str(item) for item in (
                    evidence_refs
                    if isinstance(evidence_refs, (list, tuple))
                    else ()
                )
            ),
            acceptance_result_digest=str(
                raw.get("acceptance_result_digest") or ""),
            verifier_id=str(raw.get("verifier_id") or ""),
            authority_ref=str(raw.get("authority_ref") or ""),
            authority_decision_id=str(
                raw.get("authority_decision_id") or ""),
            authority_subject_id=str(
                raw.get("authority_subject_id") or ""),
            use_context=str(
                raw.get("use_context") or "diagnostic"),
            admission_status=str(
                raw.get("admission_status") or "candidate"),
            admission_reason=str(raw.get("admission_reason") or ""),
            agent_release_id=str(raw.get("agent_release_id") or ""),
            release_batch_id=str(raw.get("release_batch_id") or ""),
            release_stage=str(raw.get("release_stage") or ""),
            routing_rule_id=str(raw.get("routing_rule_id") or ""),
            routing_plan_id=str(raw.get("routing_plan_id") or ""),
            routing_plan_version=str(
                raw.get("routing_plan_version") or ""),
            route_decision_id=str(
                raw.get("route_decision_id") or ""),
            route_epoch_id=str(raw.get("route_epoch_id") or ""),
            task_family=str(raw.get("task_family") or ""),
            release_assignment_digest=str(
                raw.get("release_assignment_digest") or ""),
            release_assignment_source=str(
                raw.get("release_assignment_source") or ""),
            model=str(raw.get("model") or ""),
            provider=str(raw.get("provider") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            agent_role=str(raw.get("agent_role") or ""),
            metrics={
                str(key): float(value)
                for key, value in (
                    metrics if isinstance(metrics, Mapping) else {}
                ).items()
            },
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
            recorded_at=float(str(raw.get("recorded_at") or time.time())),
        )


@dataclass(frozen=True)
class OutcomeCohort:
    key: str
    total: int
    success_rate: float
    user_acceptance_rate: float
    rework_rate: float
    error_rate: float
    p95_latency_ms: float
    average_cost_usd: float

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "total": self.total,
            "success_rate": self.success_rate,
            "user_acceptance_rate": self.user_acceptance_rate,
            "rework_rate": self.rework_rate,
            "error_rate": self.error_rate,
            "p95_latency_ms": self.p95_latency_ms,
            "average_cost_usd": self.average_cost_usd,
        }


@dataclass(frozen=True)
class OutcomeBreakdown:
    dimension: str
    value: str
    total: int
    success_rate: float
    user_acceptance_rate: float
    rework_rate: float
    error_rate: float
    p95_latency_ms: float
    average_cost_usd: float
    sufficient: bool = True
    min_samples: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "dimension", str(self.dimension or "").strip())
        object.__setattr__(
            self, "value", str(self.value or "unknown").strip() or "unknown")
        object.__setattr__(
            self, "total", max(0, int(self.total)))
        for name in (
            "success_rate", "user_acceptance_rate", "rework_rate",
            "error_rate", "p95_latency_ms", "average_cost_usd",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(self, "sufficient", bool(self.sufficient))
        object.__setattr__(
            self, "min_samples", max(1, int(self.min_samples)))

    def to_dict(self) -> dict[str, object]:
        return {
            "dimension": self.dimension,
            "value": self.value,
            "total": self.total,
            "success_rate": self.success_rate,
            "user_acceptance_rate": self.user_acceptance_rate,
            "rework_rate": self.rework_rate,
            "error_rate": self.error_rate,
            "p95_latency_ms": self.p95_latency_ms,
            "average_cost_usd": self.average_cost_usd,
            "sufficient": self.sufficient,
            "min_samples": self.min_samples,
        }


@dataclass(frozen=True)
class OutcomeEvaluationReport:
    total: int
    success_rate: float
    user_acceptance_rate: float
    rework_rate: float
    error_rate: float
    p95_latency_ms: float
    average_cost_usd: float
    admitted_total: int = 0
    candidate_total: int = 0
    provenance: EvaluationProvenance | None = None
    cohorts: tuple[OutcomeCohort, ...] = ()
    breakdowns: Mapping[str, tuple[OutcomeBreakdown, ...]] = field(
        default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "admitted_total", max(0, int(self.admitted_total)))
        object.__setattr__(
            self, "candidate_total", max(0, int(self.candidate_total)))
        object.__setattr__(self, "cohorts", tuple(self.cohorts))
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

    def to_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "success_rate": self.success_rate,
            "user_acceptance_rate": self.user_acceptance_rate,
            "rework_rate": self.rework_rate,
            "error_rate": self.error_rate,
            "p95_latency_ms": self.p95_latency_ms,
            "average_cost_usd": self.average_cost_usd,
            "admitted_total": self.admitted_total,
            "candidate_total": self.candidate_total,
            "provenance": (
                self.provenance.to_dict()
                if self.provenance is not None else None
            ),
            "cohorts": [item.to_dict() for item in self.cohorts],
            "breakdowns": {
                dimension: [item.to_dict() for item in items]
                for dimension, items in self.breakdowns.items()
            },
            "metadata": dict(self.metadata),
        }


__all__ = [
    "BusinessOutcome",
    "OutcomeBreakdown",
    "FeedbackSentiment",
    "OutcomeAdmissionStatus",
    "OutcomeCohort",
    "OutcomeEvaluationReport",
    "OutcomeSource",
    "OutcomeStatus",
    "OutcomeUseContext",
    "UserFeedback",
]
