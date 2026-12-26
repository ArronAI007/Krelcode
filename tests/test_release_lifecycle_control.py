"""Persistent release lifecycle, compatibility, canary and task pinning."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.decision.agent.turn.entry.query_executor import LoopTurnExecutor
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.change_admission import (
    AdmissionDecision,
    AdmissionStatus,
    ChangeCandidate,
    ChangeType,
)
from krelcode.contracts.evaluation_control import EvaluationRunManifest
from krelcode.contracts.evaluation_release import (
    ReleaseRecommendation,
    ReleaseStatus,
    RolloutPlan,
    RolloutStage,
)
from krelcode.contracts.identity import HarnessReleaseIdentity
from krelcode.contracts.release_components import ReleaseComponent, ReleaseComponentRequirement
from krelcode.contracts.release_components_derivation import evaluate_release_compatibility
from krelcode.contracts.release_lifecycle import (
    ReleaseBatchStatus,
    ReleaseLifecycleError,
    ReleaseTargetStatus,
    canary_bucket,
)
from krelcode.contracts.release_rollback import (
    ReleaseRollbackRuntimeSnapshot,
    RollbackBudgetSummary,
    RollbackSideEffectSummary,
    RollbackTaskMode,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_release import RuntimeReleaseManifest
from krelcode.decision.governance.release_control import ReleaseControlPlane
from krelcode.decision.governance.release_rollback import ReleaseRollbackOrchestrator
from krelcode.state.storage.release_lifecycle import LocalReleaseControlStore


def _runtime_release(seed: str = "a") -> RuntimeReleaseManifest:
    return RuntimeReleaseManifest(
        agent_definition={
            "id": f"agent-{seed}",
            "hash": f"agent-hash-{seed}",
        },
        prompt_release={
            "release_id": f"prompt-{seed}",
            "release_hash": f"prompt-hash-{seed}",
        },
        model_profile={
            "profile": f"profile-{seed}",
            "profile_hash": f"profile-hash-{seed}",
        },
        tool_catalog={"hash": f"tools-{seed}"},
        mcp_servers={"hash": f"mcp-{seed}"},
        plugins={"hash": f"plugins-{seed}"},
        skills={"hash": f"skills-{seed}"},
        policy_version={"version": f"policy-{seed}"},
        memory_schema={"schema": "memory-v2"},
        context_engine={"policy_version": f"context-{seed}"},
        code_version={"krelcode": "0.81.0"},
    )


def _evaluation_manifest(
    release: RuntimeReleaseManifest | None = None,
) -> EvaluationRunManifest:
    runtime_release = release or _runtime_release()
    return EvaluationRunManifest(
        evaluation_id="evaluation-1",
        dataset_hash="dataset",
        suite_hash="suite",
        krelcode_version="0.81.0",
        python_version="3.12",
        platform="test",
        provider="test",
        model="test",
        generation_hash="generation",
        harness_release_id=runtime_release.release_id,
        harness_release_hash=runtime_release.release_hash,
        prompt_release_id=str(
            runtime_release.prompt_release.get("release_id") or ""),
        prompt_release_hash=str(
            runtime_release.prompt_release.get("release_hash") or ""),
        tool_catalog_hash="tools",
        mcp_catalog_hash="mcp",
    )


def _candidate(candidate_id: str = "candidate-1") -> ChangeCandidate:
    return ChangeCandidate(
        change_type=ChangeType.PROMPT,
        target="system-prompt",
        before={"version": "1"},
        after={"version": "2"},
        candidate_id=candidate_id,
    )


def _admission(candidate_id: str = "candidate-1") -> AdmissionDecision:
    return AdmissionDecision(
        status=AdmissionStatus.ADMITTED,
        candidate_id=candidate_id,
        release_id=f"admission-{candidate_id}",
    )


def _recommendation(candidate_id: str = "candidate-1") -> ReleaseRecommendation:
    return ReleaseRecommendation(
        candidate_id=candidate_id,
        status=ReleaseStatus.CANARY,
        reason="high-risk release",
        rollout_plan=RolloutPlan(
            stage=RolloutStage.CANARY,
            traffic_percentage=20,
            observation_window_seconds=600,
            min_samples=2,
            rollback_on_success_rate_below=0.8,
            rollback_on_error_rate_above=0.1,
            rollback_on_p95_latency_ms_above=1000,
        ),
    )


def test_release_batch_canary_state_is_durable(
    tmp_path: Path,
) -> None:
    path = tmp_path / "releases.jsonl"
    controller = ReleaseControlPlane(LocalReleaseControlStore(path))
    runtime_release = _runtime_release()
    candidate = controller.register_candidate(
        _candidate(),
        admission=_admission(),
        recommendation=_recommendation(),
        runtime_release=runtime_release,
        evaluation_manifest=_evaluation_manifest(runtime_release),
    )
    batch = controller.create_batch(
        candidate.candidate_id,
        actor="reviewer",
    )

    assert candidate.status.value == "admitted"
    assert batch.status is ReleaseBatchStatus.APPROVED
    canary = controller.start_canary(
        batch.batch_id,
        actor="reviewer",
    )
    assert canary.status is ReleaseBatchStatus.CANARY
    assert canary.traffic_percentage == 20

    held, decision = controller.observe_canary(
        batch.batch_id,
        actor="observer",
        total=1,
        success_rate=1.0,
        error_rate=0.0,
        p95_latency_ms=10,
    )
    assert held.stage is RolloutStage.CANARY
    assert decision.action.value == "hold"

    gray, decision = controller.observe_canary(
        batch.batch_id,
        actor="observer",
        total=20,
        success_rate=0.95,
        error_rate=0.01,
        p95_latency_ms=100,
    )
    assert gray.stage is RolloutStage.GRAY
    assert decision.traffic_percentage == 50

    active, _decision = controller.observe_canary(
        batch.batch_id,
        actor="observer",
        total=100,
        success_rate=0.98,
        error_rate=0.01,
        p95_latency_ms=100,
    )
    assert active.status is ReleaseBatchStatus.ACTIVE

    reloaded = LocalReleaseControlStore(path)
    persisted = reloaded.get_batch(batch.batch_id)
    assert persisted is not None
    assert persisted.status is ReleaseBatchStatus.ACTIVE
    assert persisted.stage is RolloutStage.FULL
    assert len(reloaded.list_transitions(batch.batch_id)) >= 5


def test_release_dependency_compatibility_and_rollback_order(
    tmp_path: Path,
) -> None:
    components = (
        ReleaseComponent(
            "agent_definition",
            version="2",
            digest="agent-digest",
            requirements=(
                ReleaseComponentRequirement(
                    "prompt_release",
                    versions=("2",),
                    digests=("prompt-digest",),
                ),
            ),
        ),
        ReleaseComponent(
            "prompt_release",
            version="2",
            digest="prompt-digest",
            requirements=(
                ReleaseComponentRequirement(
                    "policy_version",
                    versions=("2",),
                ),
            ),
        ),
        ReleaseComponent(
            "policy_version",
            version="2",
            digest="policy-digest",
        ),
    )

    report = evaluate_release_compatibility(components)

    assert report.passed
    assert report.build_order == (
        "policy_version", "prompt_release", "agent_definition")
    assert report.rollback_order == (
        "agent_definition", "prompt_release", "policy_version")
    invalid = evaluate_release_compatibility((
        ReleaseComponent(
            "agent_definition",
            requirements=(
                ReleaseComponentRequirement(
                    "prompt_release", versions=("9",)),
            ),
        ),
        ReleaseComponent(
            "prompt_release", version="2", digest="prompt-digest"),
    ))
    assert not invalid.passed
    assert any(
        issue.startswith("version-mismatch")
        for issue in invalid.issues)
    controller = ReleaseControlPlane(LocalReleaseControlStore(
        tmp_path / "releases.jsonl"))
    candidate = controller.register_candidate(
        _candidate(),
        admission=_admission(),
        recommendation=_recommendation(),
        runtime_release=_runtime_release(),
        components=components,
        rollback_target_batch_id="batch-previous",
    )
    batch = controller.create_batch(candidate.candidate_id, actor="reviewer")
    controller.activate(batch.batch_id, actor="reviewer")
    _rolled_back, plan = controller.rollback(
        batch.batch_id,
        actor="reviewer",
        reason="dependency regression",
    )
    assert plan.component_order == report.rollback_order
    assert plan.rollback_target_batch_id == "batch-previous"


def test_canary_routing_is_deterministic_and_acknowledged(
    tmp_path: Path,
) -> None:
    path = tmp_path / "releases.jsonl"
    controller = ReleaseControlPlane(LocalReleaseControlStore(path))
    candidate = controller.register_candidate(
        _candidate(),
        admission=_admission(),
        recommendation=_recommendation(),
        runtime_release=_runtime_release(),
    )
    batch = controller.create_batch(candidate.candidate_id, actor="reviewer")
    controller.start_canary(batch.batch_id, actor="reviewer")

    first = controller.route(
        batch.batch_id,
        routing_key="session-1",
        current_batch_id="baseline",
        current_release_id="baseline-release",
        current_release_hash="baseline-hash",
    )
    second = controller.route(
        batch.batch_id,
        routing_key="session-1",
        current_batch_id="baseline",
        current_release_id="baseline-release",
        current_release_hash="baseline-hash",
    )
    assert first.to_dict() == second.to_dict()
    assert first.bucket == canary_bucket("session-1", batch.batch_id)
    assert first.selected_release_id in {
        candidate.runtime_release_id, "baseline-release"}

    controller.acknowledge_target(
        batch.batch_id,
        target_id="runtime-a",
        status=ReleaseTargetStatus.ACTIVE,
        effective_release_id=candidate.runtime_release_id,
        effective_release_hash=candidate.runtime_release_hash,
    )
    failed = controller.acknowledge_target(
        batch.batch_id,
        target_id="runtime-b",
        status=ReleaseTargetStatus.ACTIVE,
        effective_release_id="wrong-release",
        effective_release_hash="wrong-hash",
    )
    assert failed.status is ReleaseTargetStatus.FAILED
    reloaded = LocalReleaseControlStore(path)
    acknowledgement = reloaded.list_acknowledgements(batch.batch_id)
    assert len(acknowledgement) == 2
    by_target = {item.target_id: item for item in acknowledgement}
    assert by_target["runtime-a"].status is ReleaseTargetStatus.ACTIVE
    assert by_target["runtime-b"].status is ReleaseTargetStatus.FAILED
    propagation = controller.propagation(batch.batch_id)
    assert propagation.complete is False
    assert propagation.failed_targets == ("runtime-b",)
    assert propagation.mixed is True


class _Turn:
    async def run_turn(self, *_args: object, **_kwargs: object) -> str:
        return "ok"

    def bind_session(self, _session_id: object) -> None:
        return None

    def bind_call_context(self, *_args: object, **_kwargs: object) -> None:
        return None

    def bind_runtime_identity(self, _identity: object) -> None:
        return None

    def bind_environment(self, _environment: object) -> None:
        return None

    def validate_harness_release(self, _release: object) -> None:
        return None

    def validate_sandbox_binding(
        self, _binding: object, _environment: object
    ) -> None:
        return None


def test_task_release_pin_rejects_drift() -> None:
    expected = HarnessReleaseIdentity(
        release_id="runtime-a",
        release_hash="hash-a",
        release_batch_id="batch-a",
        release_stage="canary",
    )
    task = RuntimeTask(
        turn_id="turn-a",
        message="test",
        application=ApplicationRequestFactory.from_input_source(
            "test", goal="test"),
        harness_release=expected,
    )
    executor = LoopTurnExecutor(_Turn(), expected_release=expected)
    assert asyncio.run(executor.execute(task)) == "ok"

    drifted = RuntimeTask(
        turn_id="turn-b",
        message="test",
        application=task.application,
        harness_release=HarnessReleaseIdentity(
            release_id="runtime-b",
            release_hash="hash-b",
            release_batch_id="batch-b",
            release_stage="active",
        ),
    )
    with pytest.raises(RuntimeError, match="Runtime release"):
        asyncio.run(executor.execute(drifted))


def test_invalid_release_transition_is_rejected(
    tmp_path: Path,
) -> None:
    controller = ReleaseControlPlane(LocalReleaseControlStore(
        tmp_path / "releases.jsonl"))
    candidate = controller.register_candidate(
        _candidate(),
        admission=_admission(),
        recommendation=_recommendation(),
        runtime_release=_runtime_release(),
    )
    batch = controller.create_batch(candidate.candidate_id, actor="reviewer")
    controller.activate(batch.batch_id, actor="reviewer")

    with pytest.raises(ReleaseLifecycleError):
        controller.start_canary(batch.batch_id, actor="reviewer")


def test_evaluation_runtime_release_mismatch_is_rejected(
    tmp_path: Path,
) -> None:
    controller = ReleaseControlPlane(LocalReleaseControlStore(
        tmp_path / "releases.jsonl"))
    candidate = controller.register_candidate(
        _candidate(),
        admission=_admission(),
        recommendation=_recommendation(),
        runtime_release=_runtime_release("b"),
        evaluation_manifest=_evaluation_manifest(_runtime_release("a")),
    )

    assert candidate.status.value == "rejected"
    assert "evaluation-runtime-release-mismatch" in (
        candidate.compatibility.issues)


def test_release_state_transition_uses_compare_and_set(
    tmp_path: Path,
) -> None:
    path = tmp_path / "releases.jsonl"
    first = ReleaseControlPlane(LocalReleaseControlStore(path))
    candidate = first.register_candidate(
        _candidate(),
        admission=_admission(),
        recommendation=_recommendation(),
        runtime_release=_runtime_release(),
    )
    batch = first.create_batch(candidate.candidate_id, actor="reviewer")
    second = ReleaseControlPlane(LocalReleaseControlStore(path))

    first.activate(batch.batch_id, actor="reviewer-a")
    with pytest.raises(ReleaseLifecycleError, match="状态已变化"):
        second.activate(batch.batch_id, actor="reviewer-b")


def test_rollback_orchestrator_reports_residual_effects_and_budgets(
    tmp_path: Path,
) -> None:
    control = ReleaseControlPlane(LocalReleaseControlStore(
        tmp_path / "releases.jsonl"))
    candidate = control.register_candidate(
        _candidate(),
        admission=_admission(),
        recommendation=_recommendation(),
        runtime_release=_runtime_release(),
    )
    batch = control.create_batch(candidate.candidate_id, actor="reviewer")
    control.start_canary(batch.batch_id, actor="reviewer")
    control.acknowledge_target(
        batch.batch_id,
        target_id="runtime-a",
        status="active",
        effective_release_id=candidate.runtime_release_id,
        effective_release_hash=candidate.runtime_release_hash,
    )

    class Runtime:
        async def prepare_release_rollback(
            self,
            batch_id: str,
            *,
            mode: object,
        ) -> ReleaseRollbackRuntimeSnapshot:
            assert batch_id == batch.batch_id
            assert mode is RollbackTaskMode.CANCEL
            return ReleaseRollbackRuntimeSnapshot(
                batch_id=batch_id,
                affected_task_ids=("task-1",),
                cancelled_task_ids=("task-1",),
                side_effects=RollbackSideEffectSummary(
                    committed=1,
                    unknown=1,
                    task_ids=("task-1",),
                ),
                budget=RollbackBudgetSummary(
                    status="unknown_hold",
                    unknown_hold_count=1,
                    unknown_cost_usd=0.3,
                    task_ids=("task-1",),
                ),
                metadata={"budget_source": "test"},
            )

    report = asyncio.run(ReleaseRollbackOrchestrator(
        control,
        Runtime(),
    ).execute(
        batch.batch_id,
        actor="operator",
        reason="canary regression",
        mode=RollbackTaskMode.CANCEL,
    ))

    assert report.complete is False
    assert report.phases["traffic_stopped"].value == "completed"
    assert report.phases["side_effects_reviewed"].value == "unknown"
    assert report.phases["budget_settled"].value == "unknown"
    assert report.phases["targets_confirmed"].value == "pending"
    assert report.runtime.budget.unknown_hold_count == 1
