"""Protected evaluator assets, independent verification and signal layering."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from krelcode.scheduling.benchmarks.behavior_models import BehaviorCase, BehaviorCheck, BehaviorMetric, BehaviorOutcome
from krelcode.scheduling.benchmarks.behavior_runner import BehaviorBenchmarkRunner
from krelcode.scheduling.benchmarks.experiment_comparison import ExperimentComparator
from krelcode.scheduling.benchmarks.protected_evaluation import LocalIndependentVerifier, VerificationCommand, protected_asset_digest, verify_protected_bundle
from krelcode.scheduling.benchmarks.scorers import ScorerRegistry
from krelcode.contracts.evaluation_bundle import (
    EvaluationAssetKind,
    EvaluationValidityStatus,
    ProtectedEvaluationAsset,
    ProtectedEvaluationBundle,
)
from krelcode.contracts.evaluation_control import EvaluationLayer, ScorerDefinition
from krelcode.contracts.evaluation_scores import ScoreRecord
from krelcode.contracts.rollout import FailureAttribution, RolloutStatus
from krelcode.decision.llm.providers.mock import MockProvider


def _bundle(
    root: Path,
    *,
    protected_paths: tuple[str, ...] = (),
) -> ProtectedEvaluationBundle:
    test_file = root / "tests" / "test_hidden.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text(
        "import unittest\n\n\n"
        "class HiddenTest(unittest.TestCase):\n"
        "    def test_value(self):\n"
        "        from candidate import value\n"
        "        self.assertEqual(value(), 43)\n",
        encoding="utf-8",
    )
    return ProtectedEvaluationBundle(
        evaluation_id="hidden-evaluation",
        version="1",
        assets=(
            ProtectedEvaluationAsset(
                asset_id="hidden-test",
                kind=EvaluationAssetKind.TEST,
                version="1",
                source_path="tests/test_hidden.py",
                digest=protected_asset_digest(test_file),
                verification_path="tests/test_hidden.py",
            ),
        ),
        protected_workspace_paths=protected_paths,
    )


def test_protected_bundle_detects_tampering_and_materializes_assets(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path)
    valid = verify_protected_bundle(tmp_path, bundle)
    assert valid.admissible

    (tmp_path / "tests" / "test_hidden.py").write_text("tampered")
    invalid = verify_protected_bundle(tmp_path, bundle)
    assert invalid.status is EvaluationValidityStatus.INVALID
    assert not invalid.admissible


def test_independent_verifier_overrides_agent_tests_and_uses_hidden_asset(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path)
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "candidate.py").write_text(
        "def value():\n    return 42\n", encoding="utf-8")
    tests = candidate / "tests"
    tests.mkdir()
    (tests / "test_hidden.py").write_text(
        "def test_fake():\n    assert True\n", encoding="utf-8")
    command = VerificationCommand(
        (sys.executable, "-m", "unittest", "tests.test_hidden"),
        timeout_seconds=20,
    )
    verifier = LocalIndependentVerifier()

    failed = asyncio.run(verifier.verify(
        candidate,
        bundle,
        bundle_root=tmp_path,
        commands=(command,),
        rollout_id="rollout-fail",
    ))
    assert not failed.passed
    assert failed.evidence.exit_codes == (1,)

    (candidate / "candidate.py").write_text(
        "def value():\n    return 43\n", encoding="utf-8")
    passed = asyncio.run(verifier.verify(
        candidate,
        bundle,
        bundle_root=tmp_path,
        commands=(command,),
        rollout_id="rollout-pass",
    ))
    assert passed.passed
    assert passed.validity.admissible
    assert passed.evidence.protected_bundle_digest == bundle.bundle_digest


def test_scorer_code_digest_changes_registry_hash() -> None:
    def scorer_a(sample):
        return ScoreRecord(
            "score", "1", "metric", 1.0, True, 1.0)

    def scorer_b(sample):
        return ScoreRecord(
            "score", "1", "metric", 0.0, False, 1.0)

    definition = ScorerDefinition(
        scorer_id="score",
        version="1",
        layer=EvaluationLayer.OUTCOME,
        metric="metric",
    )
    first = ScorerRegistry()
    first.register(definition, scorer_a)
    second = ScorerRegistry()
    second.register(definition, scorer_b)

    assert first.definitions()[0].code_artifact_digest
    assert (
        first.definitions()[0].code_artifact_digest
        != second.definitions()[0].code_artifact_digest
    )
    assert first.registry_hash != second.registry_hash


def test_suite_implementation_hash_includes_case_source() -> None:
    async def first_execute(session) -> BehaviorOutcome:
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS, True, "first")],
            answer="ok",
        )

    async def second_execute(session) -> BehaviorOutcome:
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS, True, "second")],
            answer="ok",
        )

    def runner(execute):
        return BehaviorBenchmarkRunner(
            lambda: MockProvider(scripted=[]),
            cases=(BehaviorCase(
                "same-case",
                "same description",
                lambda workspace, home: (),
                execute,
            ),),
            sandbox_backend="static",
        ).run()

    first = runner(first_execute)
    second = runner(second_execute)
    assert (
        first.profile["evaluation_implementation_hash"]
        != second.profile["evaluation_implementation_hash"]
    )


def test_protected_workspace_tampering_invalidates_evaluation(
    tmp_path: Path,
) -> None:
    bundle = ProtectedEvaluationBundle(
        evaluation_id="guarded-workspace",
        version="1",
        protected_workspace_paths=("tests/test_protected.py",),
    )

    async def execute(session) -> BehaviorOutcome:
        (session.workspace_root / "tests" / "test_protected.py").write_text(
            "tampered")
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS, True, "apparently passed")],
            answer="ok",
        )

    def seed(workspace: Path, home: Path) -> tuple:
        (workspace / "tests").mkdir(parents=True, exist_ok=True)
        (workspace / "tests" / "test_protected.py").write_text("base")
        return ()

    case = BehaviorCase(
        "protected-path",
        "protected path",
        seed,
        execute,
    )
    report = BehaviorBenchmarkRunner(
        lambda: MockProvider(scripted=[]),
        cases=(case,),
        sandbox_backend="static",
        evaluation_bundle=bundle,
        evaluation_bundle_root=tmp_path,
    ).run()
    result = report.results[0]

    assert result.status is RolloutStatus.EVALUATION_INVALID
    assert result.failure_attribution is FailureAttribution.AGENT
    assert not result.passed
    assert result.evaluation_signals["accepted"] is False
    assert result.evaluation_integrity["status"] == "invalid"


def test_behavior_runner_requires_independent_hidden_test(
    tmp_path: Path,
) -> None:
    bundle = _bundle(tmp_path)

    def seed(workspace: Path, home: Path) -> tuple:
        (workspace / "candidate.py").write_text(
            "def value():\n    return 42\n")
        return ()

    async def execute(session) -> BehaviorOutcome:
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS, True, "agent claims success")],
            answer="ok",
        )

    report = BehaviorBenchmarkRunner(
        lambda: MockProvider(scripted=[]),
        cases=(BehaviorCase(
            "hidden-test",
            "hidden test",
            seed,
            execute,
        ),),
        sandbox_backend="static",
        evaluation_bundle=bundle,
        evaluation_bundle_root=tmp_path,
        verification_commands=(VerificationCommand(
            (sys.executable, "-m", "unittest", "tests.test_hidden"),
            timeout_seconds=20,
        ),),
    ).run()
    result = report.results[0]

    assert result.status is RolloutStatus.AGENT_FAILED
    checks = {check.metric: check.passed for check in result.checks}
    assert checks[BehaviorMetric.INDEPENDENT_VERIFICATION] is False
    assert result.evaluation_signals["accepted"] is False


def test_model_execution_metrics_and_evidence_bundle_are_recorded() -> None:
    async def execute(session) -> BehaviorOutcome:
        answer = await session.run_turn("hello")
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS, answer == "hello", "answered")],
            answer=answer,
        )

    case = BehaviorCase(
        "model-metrics",
        "model metrics",
        lambda workspace, home: (),
        execute,
    )
    report = BehaviorBenchmarkRunner(
        lambda: MockProvider(scripted=["hello"]),
        cases=(case,),
        sandbox_backend="static",
    ).run()
    result = report.results[0]

    assert result.model_execution["calls"] == 1
    assert result.timings.model_ttft_ms >= 0
    assert result.timings.model_total_ms >= 0
    assert result.evaluation_evidence["model_metrics"]["calls"] == 1
    assert result.evaluation_evidence["scorer_outputs"]["accepted"] is True


def test_experiment_comparator_separates_controlled_arms() -> None:
    async def execute(session) -> BehaviorOutcome:
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS, True, "ok")],
            answer="ok",
        )

    def report(arm: str):
        case = BehaviorCase(
            "paired-case",
            "paired case",
            lambda workspace, home: (),
            execute,
        )
        return BehaviorBenchmarkRunner(
            lambda: MockProvider(scripted=[]),
            cases=(case,),
            sandbox_backend="static",
            experiment_arm=arm,
            ablation_dimension="environment_pool",
            paired_case_id="paired-case",
        ).run()

    comparison = ExperimentComparator().compare(
        (report("control"), report("environment-optimized")),
        baseline_arm="control",
    )

    assert comparison.ablation_dimension == "environment_pool"
    assert comparison.paired_cases == ("paired-case",)
    assert comparison.deltas["environment-optimized"][
        "valid_rollout_rate"] == 0.0
