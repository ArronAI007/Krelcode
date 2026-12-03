"""Stable tuning/benchmark boundary over production Harness ports."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace

from ..contracts.change_admission import (
    AdmissionDecision,
    AdmissionGatePort,
    ChangeApproval,
    ChangeCandidate,
    EvaluationCheck,
    EvaluationReport,
    RollbackManifest,
)
from ..contracts.evaluation import (
    BehaviorFixture,
    BehaviorFixturePort,
    EvaluationHarnessPort,
    TraceReplayPort,
    VersionManifestPort,
)
from krelcode.contracts.evaluation_control import EvaluationRunManifest
from krelcode.contracts.evaluation_regression import RegressionSet
from ..contracts.governance import GovernanceDecision
from ..contracts.outcome import OutcomeEvaluationReport
from .release_policy import ReleasePolicy


@dataclass(frozen=True)
class BenchmarkPorts:
    harness: EvaluationHarnessPort
    fixtures: BehaviorFixturePort
    trace_replay: TraceReplayPort
    versions: VersionManifestPort


async def evaluate_candidate(
    ports: BenchmarkPorts,
    candidate: ChangeCandidate,
    *,
    fixture_ids: tuple[str, ...] = (),
    max_concurrency: int = 1,
) -> tuple[EvaluationReport, ...]:
    """Run the requested behavior fixtures through the production Harness."""
    fixtures = (
        tuple(ports.fixtures.get_fixture(item) for item in fixture_ids)
        if fixture_ids else tuple(ports.fixtures.list_fixtures())
    )
    semaphore = asyncio.Semaphore(max(1, min(int(max_concurrency), 64)))

    async def evaluate_one(fixture: BehaviorFixture) -> EvaluationReport:
        async with semaphore:
            report = await ports.harness.evaluate(fixture, candidate)
        if report.candidate_id != candidate.candidate_id:
            raise ValueError(
                "EvaluationHarnessPort 返回了其他候选变更的报告")
        return report

    reports = list(await asyncio.gather(
        *(evaluate_one(fixture) for fixture in fixtures)))
    return tuple(reports)


async def evaluate_and_admit(
    ports: BenchmarkPorts,
    gate: AdmissionGatePort,
    candidate: ChangeCandidate,
    *,
    fixture_ids: tuple[str, ...] = (),
    approval: ChangeApproval | None = None,
    rollback: RollbackManifest | None = None,
    policy_version: str = "",
    governance_decision: GovernanceDecision,
    production_evaluation: EvaluationReport | None = None,
    evaluation_manifest: EvaluationRunManifest | None = None,
    regressions: tuple[RegressionSet, ...] = (),
    production_outcome_report: OutcomeEvaluationReport | None = None,
    release_policy: ReleasePolicy | None = None,
    max_concurrency: int = 1,
) -> AdmissionDecision:
    """Run production fixtures, aggregate checks, then request admission."""
    reports = await evaluate_candidate(
        ports,
        candidate,
        fixture_ids=fixture_ids,
        max_concurrency=max_concurrency,
    )
    checks: list[EvaluationCheck] = []
    for report in reports:
        for check in report.checks:
            checks.append(EvaluationCheck(
                name=f"{report.candidate_id}:{check.name}",
                passed=check.passed,
                reason=check.reason,
                required=check.required,
                score=check.score,
                threshold=check.threshold,
                evidence=check.evidence,
            ))
    if production_evaluation is not None:
        checks.extend(production_evaluation.checks)
    evaluation = EvaluationReport.from_checks(
        candidate.candidate_id,
        checks,
        metadata={
            "fixture_reports": len(reports),
            "evaluation_manifest": (
                evaluation_manifest.to_dict()
                if evaluation_manifest is not None else {}
            ),
            "production_evaluation": (
                dict(production_evaluation.metadata)
                if production_evaluation is not None else {}
            ),
        },
    )
    decision = gate.admit(
        candidate,
        evaluation=evaluation,
        approval=approval,
        rollback=rollback,
        policy_version=policy_version,
        governance_decision=governance_decision,
    )
    recommendation = (release_policy or ReleasePolicy()).recommend(
        candidate_id=candidate.candidate_id,
        decision=decision,
        evaluation_manifest=evaluation_manifest,
        regressions=regressions,
        production_evaluation=production_outcome_report,
        risk=candidate.risk,
    )
    return replace(
        decision,
        release_recommendation=recommendation.to_dict(),
    )


__all__ = [
    "BehaviorFixture",
    "BehaviorFixturePort",
    "BenchmarkPorts",
    "evaluate_and_admit",
    "EvaluationHarnessPort",
    "TraceReplayPort",
    "VersionManifestPort",
    "evaluate_candidate",
]
