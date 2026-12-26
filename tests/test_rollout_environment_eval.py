"""Parallel rollout evaluation, attribution and environment comparability."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.scheduling.benchmarks.behavior_models import BehaviorCase, BehaviorCheck, BehaviorMetric, BehaviorOutcome, BehaviorReport
from krelcode.scheduling.benchmarks.behavior_runner import BehaviorBenchmarkRunner
from krelcode.scheduling.benchmarks.evaluation_manifest import build_evaluation_manifest
from krelcode.scheduling.benchmarks.ports import BenchmarkPorts, evaluate_candidate
from krelcode.contracts.change_admission import (
    ChangeCandidate,
    ChangeType,
    EvaluationCheck,
    EvaluationReport,
)
from krelcode.contracts.environment_models import (
    CleanupMode,
    CleanupPolicy,
    EnvironmentContract,
    EnvironmentKind,
    EnvironmentResourceLimits,
    EnvironmentWorkspacePolicy,
    NetworkMode,
    NetworkPolicy,
    PersistencePolicy,
)
from krelcode.contracts.environment_runtime import EnvironmentLoadProfile
from krelcode.contracts.evaluation import BehaviorFixture
from krelcode.contracts.governance import SandboxResourceLimits
from krelcode.contracts.rollout import (
    FailureAttribution,
    RolloutFailureStage,
    RolloutStatus,
)
from krelcode.core.errors import LLMHTTPError
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.scheduling.runtime.environment.lifecycle import EnvironmentLifecycleDriver
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.pool import EnvironmentPool
from krelcode.execution.safety.sandbox import ExecutionSandbox
from krelcode.state.storage.artifact_store import LocalArtifactStore


def _contract() -> EnvironmentContract:
    return EnvironmentContract(
        environment_id="evaluation",
        kind=EnvironmentKind.ISOLATED_WORKSPACE,
        network=NetworkPolicy(
            mode=NetworkMode.DENY,
            require_enforcement=False,
        ),
        resources=EnvironmentResourceLimits(
            cpu_seconds=30,
            memory_mb=512,
            storage_mb=100,
            process_limit=32,
        ),
        cleanup=CleanupPolicy(
            on_success=CleanupMode.KEEP,
            on_failure=CleanupMode.ON_TERMINAL,
        ),
        persistence=PersistencePolicy(
            snapshot_on_start=False,
            snapshot_on_complete=False,
        ),
        workspace=EnvironmentWorkspacePolicy(enabled=True),
    )


def _passing_case(case_id: str, execute) -> BehaviorCase:
    return BehaviorCase(
        case_id,
        "rollout scheduling test",
        lambda workspace, home: (),
        execute,
    )


def test_behavior_runner_applies_bounded_concurrency() -> None:
    active = 0
    maximum = 0

    async def execute(session) -> BehaviorOutcome:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.05)
        active -= 1
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS,
                True,
                "bounded rollout completed",
            )],
            answer="done",
        )

    case = _passing_case("bounded-concurrency", execute)
    report = BehaviorBenchmarkRunner(
        lambda: MockProvider(scripted=[]),
        cases=(case,),
        trials=4,
        max_concurrency=2,
        sandbox_backend="static",
    ).run()

    assert report.passed
    assert maximum == 2
    assert report.profile["max_concurrency"] == 2
    assert len(report.results) == 4


def test_provider_and_environment_failures_are_not_agent_failures() -> None:
    def failing_provider():
        raise LLMHTTPError(503, "upstream unavailable", "test")

    provider_report = BehaviorBenchmarkRunner(
        failing_provider,
        cases=(_passing_case(
            "provider-failure",
            lambda session: asyncio.sleep(0, result=BehaviorOutcome([])),
        ),),
        sandbox_backend="static",
    ).run()
    provider_result = provider_report.results[0]

    assert provider_result.status is RolloutStatus.PROVIDER_FAILED
    assert (
        provider_result.failure_attribution
        is FailureAttribution.PROVIDER
    )
    assert not provider_result.valid_for_evaluation
    assert provider_result.failure_info is not None
    assert provider_result.failure_info.stage is RolloutFailureStage.PROVIDER
    assert provider_report.case_summary()["provider-failure"][
        "provider_failures"] == 1

    environment_report = BehaviorBenchmarkRunner(
        lambda: MockProvider(scripted=[]),
        cases=(_passing_case(
            "environment-failure",
            lambda session: asyncio.sleep(0, result=BehaviorOutcome([])),
        ),),
        sandbox_backend="static",
        readiness_probe=lambda _root: {
            "passed": False,
            "reason": "test service did not start",
        },
    ).run()
    environment_result = environment_report.results[0]

    assert environment_result.status is RolloutStatus.ENVIRONMENT_FAILED
    assert (
        environment_result.failure_attribution
        is FailureAttribution.ENVIRONMENT
    )
    assert not environment_report.passed
    assert environment_report.as_dict()["summary"][
        "environment_failure_rate"] == 1.0


def test_evaluation_pool_resets_reused_environment_to_pinned_snapshot(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "base.txt").write_text("base")
    provisioner = LocalEnvironmentProvisioner(
        workspace,
        sandbox=ExecutionSandbox(
            workspace,
            backend="static",
            resource_limits=SandboxResourceLimits(
                cpu_seconds=30,
                memory_mb=512,
                storage_mb=100,
                process_limit=32,
            ),
        ),
        state_root=tmp_path / ".krelcode" / "environments",
    )
    lifecycle = EnvironmentLifecycleDriver(
        provisioner,
        artifact_store=LocalArtifactStore(
            tmp_path / ".krelcode" / "artifacts"),
        strict_contract=False,
        workspace_root=workspace,
    )
    pool = EnvironmentPool(
        provisioner,
        lifecycle,
        max_idle_per_contract=1,
    )
    contract = _contract()

    async def scenario() -> tuple[str, bool, dict[str, object]]:
        first = await pool.acquire(
            contract,
            task_id="eval-1",
            load_profile=EnvironmentLoadProfile.EVALUATION_TRIAL,
        )
        root = Path(first.instance.workspace_root)
        snapshot = await provisioner.snapshot(first.instance.instance_id)
        (root / "base.txt").write_text("dirty")
        await pool.release(
            first,
            success=True,
            keep_for_reuse=True,
        )
        second = await pool.acquire(
            contract,
            task_id="eval-2",
            restore_snapshot=snapshot,
            load_profile=EnvironmentLoadProfile.EVALUATION_TRIAL,
        )
        value = (Path(second.instance.workspace_root) / "base.txt").read_text()
        reused = bool(second.metadata.get("pool_reuse"))
        await pool.release(second, success=True)
        return value, reused, pool.metrics_snapshot().to_dict()

    value, reused, metrics = asyncio.run(scenario())

    assert value == "base"
    assert reused
    assert metrics["resets"] == 1
    assert metrics["reuse_hits"] == 1


def test_evaluation_manifest_records_environment_comparability_fields() -> None:
    manifest = build_evaluation_manifest(
        krelcode_version="0.81.0",
        dataset_hash="dataset",
        suite_hash="suite",
        provider="mock",
        model="mock",
        generation={"temperature": 0},
        harness_release_id="harness",
        harness_release_hash="harness-hash",
        prompt_release_id="prompt",
        prompt_release_hash="prompt-hash",
        tool_catalog_hash="tools",
        mcp_catalog_hash="mcp",
        retry_policy={"max_attempts": 1},
        permission_mode="default",
        sandbox_backend="static",
        sandbox_image_digest="image",
        network_policy="deny",
        resource_limits={"memory_mb": 512},
        environment_digest="environment",
        environment_template_id="code",
        environment_template_version="1.2.0",
        environment_template_digest="template-digest",
        environment_backend_version="backend-1",
        environment_pool_policy={"prewarm": 2, "reset": True},
        reset_snapshot_id="snapshot-1",
        reset_snapshot_digest="snapshot-digest",
        snapshot_size_bytes=4096,
        snapshot_object_count=12,
        fork_parent_snapshot_id="snapshot-0",
        dependency_lock_digest="lock-digest",
        service_versions={"test-service": "1.2"},
        readiness_probe_version="probe-3",
        external_state_policy_digest="external-policy-digest",
        external_state_resources=("test-db",),
        evaluation_bundle_digest="bundle-digest",
        evaluation_implementation_hash="implementation-hash",
        evaluation_policy_digest="policy-digest",
        experiment_arm="environment-optimized",
        ablation_dimension="environment_pool",
        paired_case_id="read-scope",
        environment_policy_hash="environment-policy",
        provider_execution_hash="provider-execution",
        max_concurrency=4,
        scorer_registry_hash="scorers",
        budget={"max_steps": 10},
        trials=3,
    )
    payload = manifest.to_dict()

    assert payload["environment_template_id"] == "code"
    assert payload["environment_template_version"] == "1.2.0"
    assert payload["environment_template_digest"] == "template-digest"
    assert payload["reset_snapshot_id"] == "snapshot-1"
    assert payload["dependency_lock_digest"] == "lock-digest"
    assert payload["service_versions"] == {"test-service": "1.2"}
    assert payload["readiness_probe_version"] == "probe-3"
    assert payload["snapshot_size_bytes"] == 4096
    assert payload["external_state_resources"] == ["test-db"]
    assert payload["evaluation_bundle_digest"] == "bundle-digest"
    assert payload["evaluation_implementation_hash"] == "implementation-hash"
    assert payload["evaluation_policy_digest"] == "policy-digest"
    assert payload["experiment_arm"] == "environment-optimized"
    assert payload["ablation_dimension"] == "environment_pool"
    assert payload["paired_case_id"] == "read-scope"
    assert payload["environment_policy_hash"] == "environment-policy"
    assert payload["provider_execution_hash"] == "provider-execution"
    assert payload["max_concurrency"] == 4


def test_behavior_report_round_trips_rollout_attribution() -> None:
    async def execute(session) -> BehaviorOutcome:
        return BehaviorOutcome(
            checks=[BehaviorCheck(
                BehaviorMetric.TASK_SUCCESS,
                True,
                "ok",
            )],
            answer="ok",
        )

    report = BehaviorBenchmarkRunner(
        lambda: MockProvider(scripted=[]),
        cases=(_passing_case("roundtrip", execute),),
        sandbox_backend="static",
    ).run()
    restored = BehaviorReport.from_dict(report.as_dict())
    result = restored.results[0]

    assert result.status is RolloutStatus.PASSED
    assert result.valid_for_evaluation
    assert result.rollout_id
    assert result.timings.total_ms >= result.timings.agent_ms


def test_candidate_evaluation_supports_bounded_fixture_concurrency() -> None:
    active = 0
    maximum = 0
    fixtures = tuple(
        BehaviorFixture(f"fixture-{index}", f"task {index}")
        for index in range(4)
    )

    class Fixtures:
        def list_fixtures(self) -> tuple[BehaviorFixture, ...]:
            return fixtures

        def get_fixture(self, fixture_id: str) -> BehaviorFixture:
            return next(
                item for item in fixtures if item.fixture_id == fixture_id)

    class Harness:
        async def evaluate(
            self,
            fixture: BehaviorFixture,
            candidate: ChangeCandidate,
        ) -> EvaluationReport:
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.05)
            active -= 1
            return EvaluationReport.from_checks(
                candidate.candidate_id,
                [EvaluationCheck(
                    name=fixture.fixture_id,
                    passed=True,
                    score=1.0,
                    threshold=1.0,
                )],
            )

    class Replay:
        async def replay(self, trace, fixture):
            return {}

    class Versions:
        def current(self):
            return {}

        def diff(self, left_release_id, right_release_id):
            return {}

    candidate = ChangeCandidate(
        ChangeType.PROMPT,
        "prompt",
        before={"text": "a"},
        after={"text": "b"},
    )
    reports = asyncio.run(evaluate_candidate(
        BenchmarkPorts(
            Harness(),
            Fixtures(),
            Replay(),
            Versions(),
        ),
        candidate,
        max_concurrency=2,
    ))

    assert len(reports) == 4
    assert maximum == 2
