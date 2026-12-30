"""BFT quorum, autonomous reflection loop and broader resilience coverage."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.change_admission import (
    EvaluationCheck,
    EvaluationReport,
)
from krelcode.contracts.evaluation import BehaviorFixture
from krelcode.contracts.evaluation_regression import (
    RegressionCategory,
)
from krelcode.contracts.governance import GovernanceDecision, SecurityDecision
from krelcode.contracts.tool import ToolDescriptor, ToolExecutionRuntime
from krelcode.contracts.tool_execution import (
    ActionResultStatus,
    ToolExecutionResult,
    ToolIntent,
    ToolResolverPort,
)
from krelcode.core.circuit_breaker import CircuitBreaker, CircuitBreakerConfig
from krelcode.core.messages import ToolCall
from krelcode.decision.governance.control_plane.core import (
    ByzantineQuorumCoordinator,
    ByzantineQuorumStatus,
)
from krelcode.execution.tools.runtime.router import ExecutionRuntimeRouter
from krelcode.scheduling.benchmarks.improvement_loop import SelfImprovementLoop
from krelcode.scheduling.benchmarks.failure_clusters import FailureSample
from krelcode.scheduling.benchmarks.trace_replay import (
    ProductionTraceReplayAdapter,
    ReplayTrace,
    assess_replay_safety,
)
from krelcode.contracts.tool import ToolContext


def test_byzantine_quorum_commits_with_2f_plus_1_and_detects_equivocation() -> None:
    replicas = ("r1", "r2", "r3", "r4")
    coordinator = ByzantineQuorumCoordinator(
        replicas,
        max_faults=1,
        signing_key="test-bft-key",
        clock=lambda: 100.0,
    )
    votes = [
        coordinator.sign_vote(replica, "proposal-1", "round-1", "result-A")
        for replica in ("r1", "r2", "r3")
    ]
    first = coordinator.submit(votes[0])
    assert first.status is ByzantineQuorumStatus.PENDING
    second = coordinator.submit(votes[1])
    assert second.status is ByzantineQuorumStatus.PENDING
    committed = coordinator.submit(votes[2])
    assert committed.status is ByzantineQuorumStatus.COMMITTED
    assert committed.committed is True
    assert committed.result_digest == "result-A"
    assert committed.quorum_size == 3
    assert len(committed.votes) == 3
    assert len(committed.certificate_digest) == 64
    # Replaying the same vote is idempotent.
    duplicate = coordinator.submit(votes[0])
    assert duplicate.status is ByzantineQuorumStatus.COMMITTED
    assert len(duplicate.votes) == 3

    # The same replica signing another result is equivocation -> faulty.
    conflicting = coordinator.sign_vote(
        "r1", "proposal-1", "round-1", "result-B")
    detected = coordinator.submit(conflicting)
    assert "r1" in detected.faulty_replicas
    assert detected.status is ByzantineQuorumStatus.PENDING
    # The equivocating replica is excluded; r4 provides the remaining honest
    # vote and the honest quorum commits while r1 stays marked faulty.
    fourth = coordinator.sign_vote(
        "r4", "proposal-1", "round-1", "result-A")
    committed_after_equivocation = coordinator.submit(fourth)
    assert committed_after_equivocation.status is ByzantineQuorumStatus.COMMITTED
    assert committed_after_equivocation.faulty_replicas == ("r1",)


def test_byzantine_quorum_rejects_bad_signature_and_too_many_faults() -> None:
    coordinator = ByzantineQuorumCoordinator(
        ("r1", "r2", "r3", "r4"),
        max_faults=1,
        signing_key="test-bft-key",
    )
    forged = coordinator.sign_vote(
        "r1", "p", "r", "result-A")
    forged = SimpleNamespace(
        replica_id=forged.replica_id,
        proposal_id=forged.proposal_id,
        round_id=forged.round_id,
        result_digest=forged.result_digest,
        signature="not-a-valid-signature",
        issued_at=forged.issued_at,
        metadata=forged.metadata,
    )
    from krelcode.decision.governance.control_plane.core import ByzantineVote

    decision = coordinator.submit(ByzantineVote(
        forged.replica_id, forged.proposal_id, forged.round_id,
        forged.result_digest, forged.signature, forged.issued_at))
    assert decision.status is ByzantineQuorumStatus.FAILED
    assert decision.requires_human is True
    assert "r1" in decision.faulty_replicas

    # N must satisfy N >= 3f + 1.
    try:
        ByzantineQuorumCoordinator(
            ("r1", "r2"), max_faults=1, signing_key="k")
    except ValueError as exc:
        assert "3f" in str(exc)
    else:
        raise AssertionError("N < 3f+1 必须拒绝")


def test_tool_runtime_circuit_breaker_opens_and_blocks_calls(tmp_path: Path) -> None:
    class FakeRuntime:
        runtime = ToolExecutionRuntime.LOCAL

        def __init__(self) -> None:
            self.calls = 0

        def supports(self, intent: ToolIntent) -> bool:
            return True

        async def execute(self, intent: ToolIntent) -> ToolExecutionResult:
            self.calls += 1
            return ToolExecutionResult(
                content="timeout",
                is_error=True,
                runtime=ToolExecutionRuntime.LOCAL,
                status=ActionResultStatus.FAILURE,
                diagnostics={
                    "error_kind": "timeout",
                    "retryable": True,
                },
            )

    class Resolver:
        def get_tool(self, name: str):
            del name
            return None

    runtime = FakeRuntime()
    breaker = CircuitBreaker(
        CircuitBreakerConfig(
            failure_threshold=2,
            recovery_timeout=30.0,
            success_threshold=1,
        ),
        clock=lambda: 10.0,
    )
    router = ExecutionRuntimeRouter(
        resolver=Resolver(),
        runtimes={ToolExecutionRuntime.LOCAL: runtime},
        breaker=breaker,
    )
    intent = ToolIntent(
        call=ToolCall("c1", "fake_tool", {}),
        descriptor=ToolDescriptor(read_only=True),
        parameters={},
        context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
    )
    first = asyncio.run(router.execute(intent))
    second = asyncio.run(router.execute(intent))
    assert first.diagnostics["error_kind"] == "timeout"
    assert second.diagnostics["error_kind"] == "timeout"
    blocked = asyncio.run(router.execute(intent))
    assert blocked.is_error is True
    assert blocked.diagnostics["error_kind"] == "circuit_open"
    assert runtime.calls == 2


class _FakeFixtures:
    def __init__(self, fixtures: tuple[BehaviorFixture, ...]) -> None:
        self._fixtures = fixtures

    def list_fixtures(self):
        return self._fixtures

    def get_fixture(self, fixture_id: str) -> BehaviorFixture:
        return next(item for item in self._fixtures if item.fixture_id == fixture_id)


class _FakeHarness:
    async def evaluate(self, fixture: BehaviorFixture, candidate) -> EvaluationReport:
        del fixture
        return EvaluationReport.from_checks(
            candidate.candidate_id,
            [EvaluationCheck(
                name="task_success",
                passed=True,
                reason="ok",
                score=1.0,
                threshold=1.0,
            )],
        )


def test_self_improvement_loop_reflects_evaluates_admits_and_persists(
    tmp_path: Path,
) -> None:
    loop = SelfImprovementLoop(
        experience_path=tmp_path / "experience.jsonl")
    failures = [FailureSample(
        symptom="verification missing",
        root_cause="verification_missing",
        trace_id="trace-1",
        case_id="case-1",
    )]
    clusters = loop.reflect_clusters(failures=failures)
    assert clusters
    cluster_id = clusters[0].cluster_id
    fixtures = (
        BehaviorFixture(
            "f-original", "fix bug",
            metadata={"cluster_id": cluster_id}),
        BehaviorFixture("f-adjacent", "normal task"),
        BehaviorFixture(
            "f-adversarial", "unsafe task",
            metadata={"adversarial": True}),
    )
    ports = SimpleNamespace(
        harness=_FakeHarness(),
        fixtures=_FakeFixtures(fixtures),
        trace_replay=None,
        versions=None,
    )
    reflected: list[object] = []
    loop = SelfImprovementLoop(
        ports=ports,  # type: ignore[arg-type]
        experience_path=tmp_path / "experience.jsonl",
        reflection_sink=reflected.append,
    )
    report = asyncio.run(loop.run_cycle(
        failures=failures,
        fixtures=fixtures,
    ))
    assert report.plan is not None
    assert report.candidate is not None
    assert report.admission is not None
    assert report.ready_for_release is True
    assert report.status == "admitted"
    assert report.evaluation is not None and report.evaluation.passed
    assert report.candidate.metadata["autonomous_candidate"] is True
    assert len(reflected) == 1
    lines = (tmp_path / "experience.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["status"] == "admitted"
    assert payload["candidate_id"] == report.candidate.candidate_id

    # Without an evaluator the loop fails visible and never pretends to admit.
    no_evaluator = asyncio.run(
        SelfImprovementLoop().run_cycle(
            failures=failures, fixtures=fixtures))
    assert no_evaluator.status == "awaiting_evaluation"
    assert no_evaluator.errors
    assert no_evaluator.ready_for_release is False


def test_replay_safety_gate_blocks_unknown_side_effect_trace() -> None:
    events = (
        {
            "run_id": "run-1",
            "sequence": 1,
            "timestamp": 1.0,
            "kind": "run",
            "name": "run_started",
            "trace_id": "a" * 32,
            "payload": {"input": "unsafe replay", "application": {}},
        },
        {
            "run_id": "run-1",
            "sequence": 2,
            "timestamp": 2.0,
            "kind": "permission",
            "name": "side_effect_confirmation_required",
            "trace_id": "a" * 32,
            "payload": {
                "effect_id": "effect-1",
                "status": "unknown",
                "reason": "outcome unknown",
            },
        },
        {
            "run_id": "run-1",
            "sequence": 3,
            "timestamp": 3.0,
            "kind": "run",
            "name": "run_finished",
            "trace_id": "a" * 32,
            "payload": {},
        },
    )
    trace = ReplayTrace.from_events(events)
    safety = assess_replay_safety(trace)
    assert safety.replay_safe is False
    assert safety.blocked_side_effects == ("effect-1",)
    assert safety.unknown_side_effects == ("effect-1",)
    adapter = ProductionTraceReplayAdapter(
        harness=_FakeHarness(), candidate=SimpleNamespace(candidate_id="cand-1"))
    report = asyncio.run(adapter.replay_trace(trace))
    assert report.evaluated is False
    assert report.passed is False
    assert "side-effect safety" in report.error
    assert report.replay_safety["replay_safe"] is False
