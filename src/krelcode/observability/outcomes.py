"""Durable business outcomes and production outcome evaluation."""

from __future__ import annotations

from ..core.layout import WorkspaceLayout
import hashlib
import json
import os
import threading
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Optional, Sequence

from ..contracts.change_admission import (
    EvaluationCheck,
    EvaluationReport,
)
from ..contracts.evaluation_bundle import EvaluationProvenance
from ..contracts.execution_health import (
    AgentReliabilityReport,
    ExecutionHealthReport,
    ReliabilityDimension,
    ReliabilityGrade,
)
from ..contracts.outcome import (
    BusinessOutcome,
    OutcomeAdmissionStatus,
    OutcomeCohort,
    OutcomeEvaluationReport,
    OutcomeSource,
    OutcomeStatus,
    OutcomeUseContext,
)
from ..contracts.task_observability import TaskRuntimeMetrics
from ..contracts.outcome_authority import (
    OutcomeAuthorityDenied,
    OutcomeAuthorityStorePort,
)
from ..core.redact import SecretRedactor
from .models import EventEnvelope


class OutcomeStore:
    def __init__(
        self,
        workspace_root: Path,
        *,
        path: Optional[Path] = None,
        redactor: Optional[SecretRedactor] = None,
        authority_store: OutcomeAuthorityStorePort | None = None,
        require_authority_for_manual: bool = True,
        require_authority_contexts: tuple[
            OutcomeUseContext | str, ...] = (
                OutcomeUseContext.RELEASE_GATE,
                OutcomeUseContext.COST_ACCEPTANCE,
                OutcomeUseContext.BUSINESS_ACCEPTANCE,
            ),
        trusted_verifier_ids: tuple[str, ...] = (),
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.path = path or (
            WorkspaceLayout.for_workspace(self.workspace_root).outcomes_log)
        self.redactor = redactor or SecretRedactor()
        self.authority_store = authority_store
        self.require_authority_for_manual = bool(
            require_authority_for_manual or authority_store is not None)
        self.require_authority_contexts = frozenset(
            OutcomeUseContext(item) for item in require_authority_contexts)
        self.trusted_verifier_ids = frozenset(
            str(item).strip() for item in trusted_verifier_ids
            if str(item).strip()
        )
        self._lock = threading.RLock()

    def record(self, outcome: BusinessOutcome) -> BusinessOutcome:
        with self._lock:
            context = OutcomeUseContext(outcome.use_context)
            requires_authority = (
                context in self.require_authority_contexts
                or (
                    outcome.source is OutcomeSource.MANUAL
                    and self.require_authority_for_manual
                )
            )
            if requires_authority:
                if self.authority_store is None:
                    raise OutcomeAuthorityDenied(
                        "受限 Outcome 需要 authority store")
                if not outcome.authority_ref:
                    raise OutcomeAuthorityDenied(
                        "受限 Outcome 缺少 authority_ref")
                actor = outcome.authority_subject_id
                if not actor:
                    raise OutcomeAuthorityDenied(
                        "受限 Outcome 缺少 authority_subject_id")
                if (
                    context is not OutcomeUseContext.DIAGNOSTIC
                    and not (
                        outcome.evidence_refs
                        or outcome.acceptance_result_digest
                    )
                ):
                    raise OutcomeAuthorityDenied(
                        "验收 Outcome 必须引用 Evidence 或验收摘要")
                if (
                    context is not OutcomeUseContext.DIAGNOSTIC
                    and self.trusted_verifier_ids
                    and outcome.verifier_id not in self.trusted_verifier_ids
                ):
                    raise OutcomeAuthorityDenied(
                        "Outcome verifier 不在可信集合")
                decision = self.authority_store.consume(
                    outcome.authority_ref,
                    outcome,
                    actor_id=actor,
                )
                if not decision.allowed or decision.consumption is None:
                    raise OutcomeAuthorityDenied(
                        "Outcome authority denied: "
                        + "; ".join(decision.reasons))
                outcome = replace(
                    outcome,
                    admission_status=OutcomeAdmissionStatus.ACCEPTED,
                    admission_reason="authority grant consumed",
                    authority_decision_id=(
                        decision.consumption.consumption_id),
                )
            else:
                outcome = replace(
                    outcome,
                    admission_status=OutcomeAdmissionStatus.CANDIDATE,
                    admission_reason=(
                        "diagnostic Outcome is not admissible for "
                        "acceptance or cost metrics"),
                )
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            payload = outcome.to_dict()
            if self.redactor is not None:
                rendered = self.redactor.redact(json.dumps(
                    payload, ensure_ascii=False, sort_keys=True, default=str))
                decoded = json.loads(rendered)
                payload = decoded if isinstance(decoded, dict) else payload
            descriptor = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            try:
                with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(
                        payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                    ) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(self.path, 0o600)
            finally:
                pass
            return BusinessOutcome.from_mapping(payload)

    def list(
        self,
        *,
        trace_id: str = "",
        agent_release_id: str = "",
        accepted_only: bool = False,
        limit: int = 10_000,
    ) -> tuple[BusinessOutcome, ...]:
        if not self.path.is_file():
            return ()
        output: list[BusinessOutcome] = []
        try:
            lines = self.path.read_text(
                encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ()
        for line in reversed(lines):
            if len(output) >= max(1, int(limit)):
                break
            try:
                raw = json.loads(line)
                if not isinstance(raw, Mapping):
                    continue
                outcome = BusinessOutcome.from_mapping(raw)
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            if trace_id and outcome.trace_id != trace_id:
                continue
            if (
                agent_release_id
                and outcome.agent_release_id != agent_release_id
            ):
                continue
            if accepted_only and not outcome.accepted_for_use:
                continue
            output.append(outcome)
        return tuple(output)


class OutcomeEvaluator:
    """Join production outcomes with trace metrics for evaluation/admission."""

    def evaluate(
        self,
        outcomes: Sequence[BusinessOutcome],
        events_by_trace: Mapping[str, Sequence[EventEnvelope]],
        *,
        admitted_only: bool = False,
        provenance: EvaluationProvenance | None = None,
    ) -> OutcomeEvaluationReport:
        provided = tuple(outcomes)
        admitted = tuple(
            outcome for outcome in provided if outcome.accepted_for_use)
        values = admitted if admitted_only else provided
        successes = sum(
            outcome.status is OutcomeStatus.SUCCESS for outcome in values)
        accepted = sum(
            bool(outcome.user_feedback and outcome.user_feedback.accepted)
            for outcome in values
        )
        rework = sum(
            outcome.status is OutcomeStatus.REWORK for outcome in values)
        latencies: list[float] = []
        costs: list[float] = []
        errors = 0
        grouped: dict[str, list[BusinessOutcome]] = defaultdict(list)
        for outcome in values:
            grouped[
                f"release={outcome.agent_release_id or '-'}:"
                f"batch={outcome.release_batch_id or '-'}:"
                f"stage={outcome.release_stage or '-'}:"
                f"model={outcome.model or '-'}"
            ].append(outcome)
            events = events_by_trace.get(outcome.trace_id, ())
            latency = _latency_ms(events)
            if latency is not None:
                latencies.append(latency)
            cost = _trace_cost(events)
            costs.append(cost)
            if _trace_has_error(events):
                errors += 1
        total = len(values)
        selected_provenance = provenance or _outcome_provenance(
            provided, values, events_by_trace)
        cohorts = tuple(
            _cohort(key, items, events_by_trace)
            for key, items in sorted(grouped.items())
        )
        return OutcomeEvaluationReport(
            total=total,
            success_rate=_rate(successes, total),
            user_acceptance_rate=_rate(accepted, total),
            rework_rate=_rate(rework, total),
            error_rate=_rate(errors, total),
            p95_latency_ms=_percentile(latencies, 0.95),
            average_cost_usd=(sum(costs) / total if total else 0.0),
            admitted_total=len(admitted),
            candidate_total=len(provided) - len(admitted),
            cohorts=cohorts,
            provenance=selected_provenance,
            metadata={
                "admitted_only": admitted_only,
                "provided_total": len(provided),
            },
        )

    def evaluation_report(
        self,
        candidate_id: str,
        report: OutcomeEvaluationReport,
        *,
        min_success_rate: float = 0.8,
        min_user_acceptance_rate: float = 0.7,
        max_rework_rate: float = 0.2,
        max_error_rate: float = 0.1,
        max_p95_latency_ms: float = 120_000.0,
        max_average_cost_usd: float = 5.0,
        require_admitted: bool = True,
        require_valid_provenance: bool = True,
    ) -> EvaluationReport:
        provenance_validity = (
            report.provenance.valid_for_gate()
            if report.provenance is not None else None
        )
        provenance_passed = (
            provenance_validity is not None
            and provenance_validity.admissible
        )
        checks = (
            _check(
                "evaluation.provenance_valid",
                float(provenance_passed),
                1.0,
                provenance_passed or not require_valid_provenance,
                ">=",
            ),
            _check(
                "production_outcome_admission",
                float(report.admitted_total),
                float(report.total),
                (
                    report.candidate_total == 0
                    if require_admitted else True
                ),
                ">=",
            ),
            _check(
                "production_success_rate",
                report.success_rate,
                min_success_rate,
                report.success_rate >= min_success_rate,
                ">=",
            ),
            _check(
                "production_user_acceptance",
                report.user_acceptance_rate,
                min_user_acceptance_rate,
                report.user_acceptance_rate >= min_user_acceptance_rate,
                ">=",
            ),
            _check(
                "production_rework_rate",
                report.rework_rate,
                max_rework_rate,
                report.rework_rate <= max_rework_rate,
                "<=",
            ),
            _check(
                "production_error_rate",
                report.error_rate,
                max_error_rate,
                report.error_rate <= max_error_rate,
                "<=",
            ),
            _check(
                "production_p95_latency_ms",
                report.p95_latency_ms,
                max_p95_latency_ms,
                report.p95_latency_ms <= max_p95_latency_ms,
                "<=",
            ),
            _check(
                "production_average_cost_usd",
                report.average_cost_usd,
                max_average_cost_usd,
                report.average_cost_usd <= max_average_cost_usd,
                "<=",
            ),
        )
        return EvaluationReport.from_checks(
            candidate_id,
            checks,
            metadata={
                "source": "production_outcomes",
                "sample_size": report.total,
                "admitted_total": report.admitted_total,
                "candidate_total": report.candidate_total,
                "require_admitted": require_admitted,
                "require_valid_provenance": require_valid_provenance,
                "evaluation_validity": (
                    provenance_validity.to_dict()
                    if provenance_validity is not None else None
                ),
                "evaluation_provenance": (
                    report.provenance.to_dict()
                    if report.provenance is not None else None
                ),
                "cohorts": [item.to_dict() for item in report.cohorts],
            },
        )


def _cohort(
    key: str,
    outcomes: Sequence[BusinessOutcome],
    events_by_trace: Mapping[str, Sequence[EventEnvelope]],
) -> OutcomeCohort:
    total = len(outcomes)
    latencies = [
        value for outcome in outcomes
        if (value := _latency_ms(
            events_by_trace.get(outcome.trace_id, ()))) is not None
    ]
    costs = [
        _trace_cost(events_by_trace.get(outcome.trace_id, ()))
        for outcome in outcomes
    ]
    errors = sum(
        _trace_has_error(events_by_trace.get(outcome.trace_id, ()))
        for outcome in outcomes
    )
    return OutcomeCohort(
        key=key,
        total=total,
        success_rate=_rate(sum(
            outcome.status is OutcomeStatus.SUCCESS for outcome in outcomes
        ), total),
        user_acceptance_rate=_rate(sum(
            bool(outcome.user_feedback and outcome.user_feedback.accepted)
            for outcome in outcomes
        ), total),
        rework_rate=_rate(sum(
            outcome.status is OutcomeStatus.REWORK for outcome in outcomes
        ), total),
        error_rate=_rate(errors, total),
        p95_latency_ms=_percentile(latencies, 0.95),
        average_cost_usd=(sum(costs) / total if total else 0.0),
    )


def _outcome_provenance(
    provided: Sequence[BusinessOutcome],
    selected: Sequence[BusinessOutcome],
    events_by_trace: Mapping[str, Sequence[EventEnvelope]],
) -> EvaluationProvenance:
    trace_gap_count = 0
    missing_event_count = 0
    evidence_refs: list[str] = []
    for outcome in selected:
        events = events_by_trace.get(outcome.trace_id, ())
        evidence_refs.extend((
            *outcome.evidence_refs,
            *outcome.artifact_ids,
        ))
        sequences = sorted({
            int(event.sequence) for event in events
            if int(event.sequence) > 0
        })
        if not sequences:
            trace_gap_count += 1
            missing_event_count += 1
            continue
        missing = max(0, sequences[-1] - len(sequences))
        if missing:
            trace_gap_count += 1
            missing_event_count += missing
    dataset_digest = hashlib.sha256(json.dumps(
        [
            {
                "outcome_id": outcome.outcome_id,
                "task_id": outcome.task_id,
                "trace_id": outcome.trace_id,
                "status": OutcomeStatus(outcome.status).value,
                "admission_status": OutcomeAdmissionStatus(
                    outcome.admission_status).value,
            }
            for outcome in selected
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return EvaluationProvenance(
        evaluator_id="production-outcome-evaluator",
        evaluator_kind="outcome_cohort_evaluator",
        method="production_outcome_cohorts",
        method_version="1",
        dataset_id="production-outcomes",
        dataset_version="1",
        dataset_digest=dataset_digest,
        sample_count=len(selected),
        expected_sample_count=len(provided),
        trace_count=sum(
            bool(events_by_trace.get(outcome.trace_id))
            for outcome in selected
        ),
        trace_gap_count=trace_gap_count,
        missing_event_count=missing_event_count,
        evidence_refs=tuple(evidence_refs),
    )


def _check(
    name: str,
    score: float,
    threshold: float,
    passed: bool,
    operator: str,
) -> EvaluationCheck:
    return EvaluationCheck(
        name=name,
        passed=passed,
        reason=f"{score:g} {operator} {threshold:g}",
        score=score,
        threshold=threshold,
    )


def _latency_ms(events: Sequence[EventEnvelope]) -> Optional[float]:
    started = next((
        event.timestamp for event in events
        if event.name == "run_started"
    ), None)
    terminal = next((
        event.timestamp for event in reversed(events)
        if event.name in {
            "run_finished",
            "run_failed",
            "run_cancelled",
        }
    ), None)
    if started is None or terminal is None:
        return None
    return max(0.0, (terminal - started) * 1000.0)


def _trace_cost(events: Sequence[EventEnvelope]) -> float:
    total = 0.0
    for event in events:
        usage = event.payload.get("usage")
        if not isinstance(usage, Mapping):
            continue
        try:
            total += max(0.0, float(usage.get("cost_usd") or 0.0))
        except (TypeError, ValueError):
            continue
    return total


def _trace_has_error(events: Sequence[EventEnvelope]) -> bool:
    return any(event.kind == "error" or event.name == "run_failed"
               for event in events)


def _rate(value: int, total: int) -> float:
    return value / total if total else 0.0


def _percentile(values: Sequence[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(
        len(ordered) - 1,
        max(0, int(round((len(ordered) - 1) * percentile))),
    )
    return ordered[index]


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
    "OutcomeEvaluator",
    "OutcomeStore",
    "build_agent_reliability_report",
]
