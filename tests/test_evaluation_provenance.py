"""Evaluation provenance, coverage and trace-gap contracts."""

from __future__ import annotations

from krelcode.contracts.evaluation_bundle import EvaluationProvenance
from krelcode.contracts.outcome import (
    BusinessOutcome,
    OutcomeAdmissionStatus,
    OutcomeSource,
    OutcomeStatus,
    OutcomeUseContext,
)
from krelcode.observability.models import EventEnvelope
from krelcode.observability.outcomes import OutcomeEvaluator


def test_evaluation_provenance_gate_detects_coverage_and_trace_gaps() -> None:
    provenance = EvaluationProvenance(
        evaluator_id="judge-v1",
        evaluator_kind="llm_judge",
        method="rubric",
        method_version="3",
        dataset_id="coding-eval",
        dataset_version="2026-12",
        dataset_digest="a" * 64,
        sample_count=7,
        expected_sample_count=10,
        trace_count=10,
        trace_gap_count=1,
        missing_event_count=3,
    )
    invalid = provenance.valid_for_gate(
        minimum_sample_coverage=0.8,
        max_trace_gap_count=0,
    )
    assert invalid.status.value == "invalid"
    assert {item.code for item in invalid.checks} == {
        "evaluation.dataset_identity",
        "evaluation.sample_coverage",
        "evaluation.trace_gaps",
    }
    assert invalid.metadata["dataset_digest"] == "a" * 64


def test_outcome_evaluator_records_evaluator_dataset_and_trace_coverage() -> None:
    outcome = BusinessOutcome(
        trace_id="trace-1",
        task_id="task-1",
        status=OutcomeStatus.SUCCESS,
        source=OutcomeSource.CI,
        use_context=OutcomeUseContext.COST_ACCEPTANCE,
        admission_status=OutcomeAdmissionStatus.ACCEPTED,
        evidence_refs=("ci:run-1",),
    )
    events = {
        "trace-1": (
            EventEnvelope(
                run_id="run-1",
                sequence=1,
                timestamp=1.0,
                kind="run",
                name="run_started",
                trace_id="trace-1",
            ),
            EventEnvelope(
                run_id="run-1",
                sequence=3,
                timestamp=2.0,
                kind="run",
                name="run_finished",
                trace_id="trace-1",
            ),
        ),
    }
    report = OutcomeEvaluator().evaluate(
        (outcome,), events, admitted_only=True)
    provenance = report.provenance
    assert provenance is not None
    assert provenance.evaluator_id == "production-outcome-evaluator"
    assert provenance.method_version == "1"
    assert provenance.sample_count == 1
    assert provenance.trace_gap_count == 1
    assert provenance.missing_event_count == 1
    assert provenance.dataset_digest
    assert provenance.evidence_refs == ("ci:run-1",)

    evaluation = OutcomeEvaluator().evaluation_report(
        "candidate-1",
        report,
    )
    provenance_check = next(
        item for item in evaluation.checks
        if item.name == "evaluation.provenance_valid")
    assert provenance_check.passed is False
