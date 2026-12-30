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
from typing import Iterable, Mapping, Optional, Sequence

from ..contracts.change_admission import (
    EvaluationCheck,
    EvaluationReport,
)
from ..contracts.evaluation_bundle import EvaluationProvenance
from ..contracts.execution_health import (
    build_agent_reliability_report as build_agent_reliability_report,
)
from ..contracts.outcome import (
    BusinessOutcome,
    OutcomeAdmissionStatus,
    OutcomeBreakdown,
    OutcomeCohort,
    OutcomeEvaluationReport,
    OutcomeSource,
    OutcomeStatus,
    OutcomeUseContext,
)
from ..contracts.outcome_authority import (
    OutcomeAuthorityDenied,
    OutcomeAuthorityStorePort,
)
from ..contracts.task_observability import (
    ErrorRateCategory,
    ErrorRateReport,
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
        min_samples: int = 1,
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
        breakdowns = _dimension_breakdowns(
            values, events_by_trace, min_samples=min_samples)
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
            breakdowns=breakdowns,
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


_BREAKDOWN_DIMENSIONS = (
    "task_family",
    "agent_id",
    "agent_role",
    "provider",
    "model",
)


def _dimension_breakdowns(
    outcomes: Sequence[BusinessOutcome],
    events_by_trace: Mapping[str, Sequence[EventEnvelope]],
    *,
    min_samples: int = 1,
) -> dict[str, tuple[OutcomeBreakdown, ...]]:
    minimum = max(1, int(min_samples))
    output: dict[str, tuple[OutcomeBreakdown, ...]] = {}
    for dimension in _BREAKDOWN_DIMENSIONS:
        grouped: dict[str, list[BusinessOutcome]] = defaultdict(list)
        for outcome in outcomes:
            raw_value = getattr(outcome, dimension, "")
            key = str(raw_value or "").strip() or "unknown"
            grouped[key].append(outcome)
        entries: list[OutcomeBreakdown] = []
        for key, items in sorted(grouped.items()):
            cohort = _cohort(key, items, events_by_trace)
            entries.append(OutcomeBreakdown(
                dimension=dimension,
                value=key,
                total=cohort.total,
                success_rate=cohort.success_rate,
                user_acceptance_rate=cohort.user_acceptance_rate,
                rework_rate=cohort.rework_rate,
                error_rate=cohort.error_rate,
                p95_latency_ms=cohort.p95_latency_ms,
                average_cost_usd=cohort.average_cost_usd,
                sufficient=cohort.total >= minimum,
                min_samples=minimum,
            ))
        output[dimension] = tuple(entries)
    return output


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
def build_error_rate_report(
    events: Iterable[EventEnvelope],
) -> ErrorRateReport:
    """Classify persisted execution events into error-rate dimensions."""
    items = list(events)
    llm_attempts = 0
    llm_failures = 0
    llm_timeouts = 0
    llm_rate_limits = 0
    llm_format_errors = 0
    tool_calls = 0
    tool_failures = 0
    tool_timeouts = 0
    tool_validation_failures = 0
    acceptance_checks = 0
    acceptance_failures = 0
    for event in items:
        payload = event.payload
        if event.name == "llm_attempt_completed":
            llm_attempts += 1
            failed, timeout, rate_limited, format_error = (
                _classify_llm_attempt(payload))
            if failed:
                llm_failures += 1
            if timeout:
                llm_timeouts += 1
            if rate_limited:
                llm_rate_limits += 1
            if format_error:
                llm_format_errors += 1
            continue
        if event.name == "tool_call_completed":
            tool_calls += 1
            execution = payload.get("execution")
            execution = execution if isinstance(execution, Mapping) else {}
            diagnostics = payload.get("diagnostics")
            diagnostics = (
                diagnostics if isinstance(diagnostics, Mapping) else {})
            is_error = bool(payload.get("is_error"))
            status = str(execution.get("status") or "").lower()
            if not is_error and status in {"failed", "failure", "error"}:
                is_error = True
            if not is_error:
                continue
            tool_failures += 1
            category_text = " ".join((
                str(execution.get("error_category") or ""),
                str(diagnostics.get("error_kind") or ""),
                str(diagnostics.get("error_category") or ""),
                status,
            )).lower()
            if any(token in category_text for token in (
                "timeout", "deadline", "timed_out",
            )):
                tool_timeouts += 1
            if any(token in category_text for token in (
                "validation", "schema", "invalid_arguments",
                "invalid_result", "invalid_parameters",
            )):
                tool_validation_failures += 1
            continue
        if event.name == "acceptance_evaluated":
            acceptance_checks += 1
            acceptance = payload.get("acceptance")
            acceptance = (
                acceptance if isinstance(acceptance, Mapping) else payload)
            passed = acceptance.get("passed")
            status = str(acceptance.get("status") or "").lower()
            failed = (
                passed is False
                or str(passed).lower() in {"false", "0", "failed"}
                or status in {"failed", "failure", "rejected", "error"}
            )
            if failed:
                acceptance_failures += 1
    def category(
        code: str,
        label: str,
        count: int,
        denominator: int,
        denominator_label: str,
        sources: Mapping[str, int] | None = None,
    ) -> ErrorRateCategory:
        return ErrorRateCategory(
            code=code,
            label=label,
            count=count,
            denominator=denominator,
            rate=_rate(count, denominator),
            denominator_label=denominator_label,
            sources=sources or {},
        )
    categories = (
        category(
            "timeout",
            "超时错误率",
            llm_timeouts + tool_timeouts,
            llm_attempts + tool_calls,
            "llm_attempts + tool_calls",
            {"llm": llm_timeouts, "tool": tool_timeouts},
        ),
        category(
            "rate_limit",
            "限流错误率",
            llm_rate_limits,
            llm_attempts,
            "llm_attempts",
            {"llm": llm_rate_limits},
        ),
        category(
            "validation_failure",
            "验证失败率",
            acceptance_failures,
            acceptance_checks,
            "acceptance_checks",
            {"acceptance": acceptance_failures},
        ),
        category(
            "tool_failure",
            "工具调用失败率",
            tool_failures,
            tool_calls,
            "tool_calls",
            {"tool": tool_failures},
        ),
        category(
            "model_format_error",
            "模型输出格式错误率",
            llm_format_errors,
            llm_attempts,
            "llm_attempts",
            {"llm": llm_format_errors},
        ),
        category(
            "llm_failure",
            "LLM 调用失败率",
            llm_failures,
            llm_attempts,
            "llm_attempts",
            {"llm": llm_failures},
        ),
        category(
            "tool_timeout",
            "工具超时错误率",
            tool_timeouts,
            tool_calls,
            "tool_calls",
            {"tool": tool_timeouts},
        ),
        category(
            "tool_validation_failure",
            "工具参数/结果验证失败率",
            tool_validation_failures,
            tool_calls,
            "tool_calls",
            {"tool": tool_validation_failures},
        ),
    )
    return ErrorRateReport(
        llm_attempts=llm_attempts,
        llm_failures=llm_failures,
        tool_calls=tool_calls,
        tool_failures=tool_failures,
        acceptance_checks=acceptance_checks,
        acceptance_failures=acceptance_failures,
        categories=categories,
        metadata={
            "scope": "persisted_observability_events",
            "rate_formula": "count / denominator; 0 when denominator is 0",
            "source_events": len(items),
        },
    )
def _classify_llm_attempt(
    payload: Mapping[str, object],
) -> tuple[bool, bool, bool, bool]:
    outcome = str(payload.get("outcome") or "").strip().lower()
    error_kind = str(payload.get("error_kind") or "").strip().lower()
    error_type = str(payload.get("error_type") or "").strip().lower()
    termination = str(payload.get("termination") or "").strip().lower()
    failure_origin = str(
        payload.get("failure_origin") or "").strip().lower()
    failed = (
        outcome not in {"", "completed", "success", "succeeded"}
        or bool(error_kind and error_kind not in {"none", "ok"})
        or bool(error_type)
    )
    signals = " ".join((
        error_kind, error_type, termination, failure_origin))
    timeout = any(token in signals for token in ("timeout", "deadline"))
    rate_limited = (
        error_kind in {"rate_limited", "rate_limit"}
        or "rate_limit" in signals
        or "ratelimit" in signals
        or "too_many_requests" in signals
    )
    format_error = (
        error_kind in {
            "protocol_error", "format_error", "invalid_format",
            "output_format_error",
        }
        or any(
            token in signals
            for token in ("protocol", "json", "format_error", "malformed")
        )
    )
    return failed, timeout, rate_limited, format_error
__all__ = [
    "OutcomeEvaluator",
    "OutcomeStore",
    "build_agent_reliability_report",
    "build_error_rate_report",
]
