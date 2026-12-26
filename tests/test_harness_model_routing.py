"""Harness event projection and durable model-routing state."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.model.routing import HarnessRoutingTracker
from krelcode.contracts.gateway_routing_policy import (
    ModelRouteTier,
    ModelRoutingAutonomyPolicy,
    ModelRoutingPlan,
    ModelRoutingProfile,
    RoutingTaskState,
    StepEvidenceSource,
    StepRoutingOutcome,
    StepScoreStatus,
    TurnModelPin,
)
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.core.events import AcceptanceEvaluated, ModelRouteSelected, RunStarted, StepStarted, ToolCallCompleted
from krelcode.core.context_events import ContextCompressed
from krelcode.core.messages import ToolCall
from krelcode.core.events import EventBus
from krelcode.scheduling.gateway.model_routing import assess_route_switch_cost, evaluate_route_autonomy, evaluate_route_autonomy_by_family
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.scheduling.runtime.execution.task_state_store import state_from_mapping, state_to_mapping
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def test_harness_tracker_emits_explicit_step_evidence() -> None:
    tracker = HarnessRoutingTracker()
    tracker.set_task_context(
        task_type="code_explanation",
        task_family="project-a:code_explanation",
    )
    tracker.observe(RunStarted(
        "explain code",
        turn_id="turn-a",
        session_id="session-a",
        task_id="runtime-a",
        business_task_id="task-a",
    ))
    tracker.observe(StepStarted(1))
    tracker.observe(ModelRouteSelected({
        "route_tier": "standard",
        "selected_model": "standard-model",
        "route_decision_id": "route-a",
        "routing_plan_id": "coding",
        "routing_plan_version": "1",
    }))
    accepted = tracker.observe(ToolCallCompleted(
        ToolCall("tool-a", "run_command", {"command": "pytest -q"}),
        "1 passed",
        False,
        data={"command": "pytest -q"},
    ))
    tracker.observe(StepStarted(2))
    signals = tracker.signals(2)

    assert accepted[-1].status is StepScoreStatus.ACCEPTED
    assert accepted[-1].evidence_source is StepEvidenceSource.TEST
    assert accepted[-1].task_family == "project-a:code_explanation"
    assert signals.previous_step_status is StepScoreStatus.ACCEPTED
    assert signals.likely_simple
    assert signals.task_family == "project-a:code_explanation"

    tracker.observe(ContextCompressed(
        before_tokens=100,
        after_tokens=40,
    ))
    assert tracker.cache_epoch == "2"
    assert tracker.cache_epoch_reason == "context_compression"


def test_harness_tracker_records_verifier_outcome_and_failed_tool() -> None:
    tracker = HarnessRoutingTracker()
    tracker.set_task_context(task_type="bug_fix", task_family="repo:bug_fix")
    tracker.observe(RunStarted(
        "fix",
        turn_id="turn-b",
        task_id="runtime-b",
        business_task_id="task-b",
    ))
    tracker.observe(StepStarted(1))
    failed = tracker.observe(ToolCallCompleted(
        ToolCall("tool-b", "run_command", {"command": "pytest -q"}),
        "1 failed",
        True,
        data={"command": "pytest -q"},
    ))
    assert failed[-1].status is StepScoreStatus.REJECTED
    assert failed[-1].evidence_source is StepEvidenceSource.TEST

    verified = tracker.observe(AcceptanceEvaluated({
        "status": "passed",
        "evidence": [],
    }))
    assert verified[-1].status is StepScoreStatus.ACCEPTED
    assert verified[-1].evidence_source is StepEvidenceSource.VERIFIER


def test_agent_emit_auto_records_outcome_and_publishes_state() -> None:
    provider = MockProvider(scripted=["unused"])
    loop = AgentLoop(
        llm=provider,
        registry=ToolRegistry([]),
        tool_context=ToolContext(workspace_root=Path(".")),
        policy=AllowAllPolicy(),
        bus=EventBus(),
        system_prompt="SYS",
    )
    outcomes: list[StepRoutingOutcome] = []
    states: list[RoutingTaskState] = []
    provider.record_step_outcome = outcomes.append

    async def sink(state: RoutingTaskState) -> None:
        states.append(state)

    loop.set_routing_state_sink(sink)
    loop.routing_tracker.set_task_context(
        task_type="bug_fix",
        task_family="repo:bug_fix",
    )

    async def scenario() -> None:
        await loop._emit(RunStarted(
            "fix",
            turn_id="turn-c",
            task_id="runtime-c",
            business_task_id="task-c",
        ))
        await loop._emit(StepStarted(1))
        await loop._emit(ToolCallCompleted(
            ToolCall("tool-c", "run_command", {"command": "pytest"}),
            "failed",
            True,
            data={"command": "pytest"},
        ))

    asyncio.run(scenario())

    assert outcomes[-1].status is StepScoreStatus.REJECTED
    assert outcomes[-1].task_id == "task-c"
    assert states[-1].task_family == "repo:bug_fix"
    assert int(states[-1].cache_epoch) >= 1


def test_turn_pin_survives_runtime_task_state_roundtrip() -> None:
    pin = TurnModelPin(
        turn_route_key="tenant\0principal\0session\0turn\0task\0exec\0plan",
        plan_id="coding",
        plan_version="3",
        step_id="turn:step:2",
        tier=ModelRouteTier.ECONOMY,
        model_alias="coding-economy",
        route_decision_id="route-a",
        route_epoch_id="epoch-a",
        cache_epoch="4",
        switch_reason="new_turn",
        task_family="repo:bug_fix",
    )
    state = RuntimeTaskState(
        task_id="task-a",
        turn_id="turn-a",
        status=RuntimeTaskStatus.RUNNING,
        business_task_id="business-a",
        routing_state=RoutingTaskState(
            turn_model_pin=pin,
            cache_epoch="4",
            cache_epoch_reason="new_turn",
            task_family="repo:bug_fix",
        ),
    )
    restored = state_from_mapping(state_to_mapping(state))

    assert restored.routing_state.turn_model_pin == pin
    assert restored.routing_state.cache_epoch == "4"
    assert restored.routing_state.task_family == "repo:bug_fix"


def test_autonomy_is_filtered_by_task_family() -> None:
    policy = ModelRoutingAutonomyPolicy(
        minimum_scored_steps=3,
        minimum_sessions=2,
        minimum_score_coverage=1.0,
        promote_acceptable_rate=0.9,
        revoke_minimum_scored_steps=3,
        revoke_acceptable_rate=0.7,
    )
    outcomes = tuple(
        StepRoutingOutcome(
            task_id="task-a",
            step_id=f"a-{index}",
            status=StepScoreStatus.ACCEPTED,
            session_id=f"session-{index % 2}",
            task_family="good-family",
            tier=ModelRouteTier.ECONOMY,
            evidence_source=StepEvidenceSource.TEST,
        )
        for index in range(3)
    ) + tuple(
        StepRoutingOutcome(
            task_id="task-b",
            step_id=f"b-{index}",
            status=StepScoreStatus.REJECTED,
            session_id=f"session-{index % 2}",
            task_family="bad-family",
            tier=ModelRouteTier.ECONOMY,
            evidence_source=StepEvidenceSource.TEST,
        )
        for index in range(3)
    )

    good = evaluate_route_autonomy(
        outcomes,
        policy,
        routed_steps=3,
        task_family="good-family",
    )
    bad = evaluate_route_autonomy(
        outcomes,
        policy,
        routed_steps=3,
        task_family="bad-family",
    )
    by_family = evaluate_route_autonomy_by_family(
        outcomes,
        policy,
        routed_steps_by_family={
            "good-family": 3,
            "bad-family": 3,
        },
    )

    assert good.promote
    assert not good.revoke
    assert bad.revoke
    assert not bad.promote
    assert by_family["good-family"].promote
    assert by_family["bad-family"].revoke


def test_shadow_outcomes_never_grant_economy_trust() -> None:
    policy = ModelRoutingAutonomyPolicy(
        minimum_scored_steps=1,
        minimum_sessions=1,
        minimum_score_coverage=0.0,
        promote_acceptable_rate=0.8,
        revoke_minimum_scored_steps=1,
        revoke_acceptable_rate=0.5,
    )
    report = evaluate_route_autonomy(
        (StepRoutingOutcome(
            task_id="task-shadow",
            step_id="step-shadow",
            status=StepScoreStatus.ACCEPTED,
            session_id="session-a",
            task_family="repo:shadow",
            tier=ModelRouteTier.ECONOMY,
            evidence_source=StepEvidenceSource.TEST,
            metadata={"routing_mode": "shadow"},
        ),),
        policy,
        routed_steps=1,
        task_family="repo:shadow",
    )

    assert report.scored_steps == 0
    assert not report.promote


def test_switch_cost_uses_cache_and_rework_penalties() -> None:
    plan = ModelRoutingPlan(
        plan_id="coding",
        version="1",
        purpose="coding",
        profiles=(
            ModelRoutingProfile("economy", "cheap", cost_weight=0.2),
            ModelRoutingProfile("standard", "standard", cost_weight=1.0),
            ModelRoutingProfile("premium", "premium", cost_weight=4.0),
        ),
    )
    allowed = assess_route_switch_cost(
        plan,
        "standard",
        "economy",
        reference_cost_usd=1.0,
        cache_rebuild_cost_usd=0.1,
        expected_rework_cost_usd=0.1,
    )
    blocked = assess_route_switch_cost(
        plan,
        "standard",
        "economy",
        reference_cost_usd=1.0,
        cache_rebuild_cost_usd=0.5,
        expected_rework_cost_usd=0.5,
    )

    assert allowed.switch_allowed is True
    assert blocked.switch_allowed is False
    assert blocked.reason == "estimated_saving_below_switch_cost"
