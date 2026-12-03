"""Turn-pinned deterministic routing, autonomy and replay."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import replace

from krelcode.benchmarks.model_routing_replay import (
    RoutingReplayCase,
    replay_model_routing,
)
from krelcode.contracts.gateway_metrics import GatewayAttemptMetrics
from krelcode.contracts.gateway_request import GatewayContext, LLMGatewayRequest
from krelcode.contracts.gateway_routing import ModelAlias, ModelRouteTarget
from krelcode.contracts.gateway_routing_policy import (
    ModelRouteSwitchReason,
    ModelRouteTier,
    ModelRoutingAutonomyPolicy,
    ModelRoutingPlan,
    ModelRoutingProfile,
    RouteAutonomyReport,
    StepEvidenceSource,
    StepRoutingOutcome,
    StepRoutingSignals,
    StepScoreStatus,
    TurnModelPin,
)
from krelcode.contracts.outcome import (
    BusinessOutcome,
    OutcomeSource,
    OutcomeStatus,
    UserFeedback,
)
from krelcode.gateway.llm import LLMGateway
from krelcode.gateway.metrics import InMemoryGatewayMetrics
from krelcode.gateway.model_routing import (
    decide_step_route,
    evaluate_route_autonomy,
)
from krelcode.llm.base import (
    EvidenceChannel,
    LLMEvent,
    PreparedLLMRequest,
    ProviderCapabilities,
    StreamFinished,
    TextDelta,
    ToolSpec,
)
from krelcode.core.messages import Message


class RoutingProvider:
    def __init__(
        self,
        name: str,
        *,
        cost_class: str,
        quality_score: float,
    ) -> None:
        self.name = name
        self.model = f"{name}-model"
        self.model_version = f"{name}-v1"
        self.endpoint_id = f"{name}-endpoint"
        self.quality_score = quality_score
        self.capabilities = ProviderCapabilities(
            cost_class=cost_class,
            supports_streaming=True,
        )
        self.calls = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        self.calls += 1
        yield TextDelta("ok")
        yield StreamFinished(
            Message.assistant("ok"),
            usage={"input_tokens": 2, "output_tokens": 1},
        )

    def prepare_request(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> PreparedLLMRequest:
        body = self.name.encode()
        return PreparedLLMRequest(
            provider=self.name,
            model=self.model,
            url=f"https://{self.name}.invalid",
            headers={},
            body=body,
            request_body_tokens=1,
            payload_digest=hashlib.sha256(body).hexdigest(),
            output_limit_tokens=4,
        )

    async def stream_prepared(
        self,
        prepared: PreparedLLMRequest,
    ) -> AsyncIterator[LLMEvent]:
        async for event in self.stream([]):
            yield event


def _plan() -> ModelRoutingPlan:
    return ModelRoutingPlan(
        plan_id="coding-default",
        version="1",
        purpose="coding",
        quality_floor=0.8,
        profiles=(
            ModelRoutingProfile(
                "economy", "coding-economy", cost_weight=0.2),
            ModelRoutingProfile(
                "standard", "coding-standard", cost_weight=1.0),
            ModelRoutingProfile(
                "premium", "coding-premium", cost_weight=4.0),
        ),
    )


def _gateway(
    *,
    mode: str = "enabled",
    metrics: InMemoryGatewayMetrics | None = None,
) -> LLMGateway:
    providers = {
        "cheap": RoutingProvider(
            "cheap", cost_class="economy", quality_score=0.84),
        "standard": RoutingProvider(
            "standard", cost_class="standard", quality_score=0.9),
        "premium": RoutingProvider(
            "premium", cost_class="premium", quality_score=0.98),
    }
    aliases = {
        name: ModelAlias(
            alias=name,
            version="1",
            minimum_quality_score=0.8,
            targets=(ModelRouteTarget(
                provider=provider_name,
                model=providers[provider_name].model,
                model_version=providers[provider_name].model_version,
                quality_score=providers[provider_name].quality_score,
            ),),
        )
        for name, provider_name in (
            ("coding-economy", "cheap"),
            ("coding-standard", "standard"),
            ("coding-premium", "premium"),
        )
    }
    return LLMGateway(
        providers,
        model_aliases=aliases,
        model_routing_plans={"coding-default": _plan()},
        routing_mode=mode,
        metrics=metrics,
    )


def _request(
    *,
    step_id: str,
    signals: StepRoutingSignals,
) -> LLMGatewayRequest:
    context = GatewayContext(
        request_id=f"request-{step_id}",
        tenant_id="tenant-a",
        principal_id="principal-a",
        task_id="task-a",
        session_id="session-a",
        turn_id="turn-a",
    )
    return LLMGatewayRequest(
        context=context,
        metadata={
            "model_routing_plan_id": "coding-default",
            "economy_enabled": True,
            "routing_task_family": "repo:bug_fix",
            "step_routing_signals": signals.to_dict(),
        },
    )


def test_llm_gateway_pins_model_until_explicit_cache_epoch() -> None:
    gateway = _gateway()
    first = gateway.route(_request(
        step_id="step-1",
        signals=StepRoutingSignals(
            step_id="step-1",
            previous_step_status=StepScoreStatus.ACCEPTED,
            likely_simple=True,
            cache_epoch="0",
            evidence_source=StepEvidenceSource.TEST,
        ),
    ))
    assert first.provider_name == "cheap"
    assert first.model_route is not None
    assert first.model_route.route_tier == "economy"
    assert first.model_route.task_family == "repo:bug_fix"
    assert first.model_route.switch_reason == "new_turn"
    gateway.model_routing_plans["coding-default"] = replace(
        _plan(), version="2")

    pinned = gateway.route(_request(
        step_id="step-2",
        signals=StepRoutingSignals(
            step_id="step-2",
            requires_design_judgement=True,
            cache_epoch="0",
            evidence_source=StepEvidenceSource.VERIFIER,
        ),
    ))
    assert pinned.provider_name == "cheap"
    assert pinned.model_route is not None
    assert pinned.model_route.route_decision_id == (
        first.model_route.route_decision_id)
    assert pinned.model_route.routing_plan_version == "1"
    assert pinned.model_route.step_id == "step-2"

    rerouted = gateway.route(_request(
        step_id="step-3",
        signals=StepRoutingSignals(
            step_id="step-3",
            requires_design_judgement=True,
            cache_epoch="1",
            evidence_source=StepEvidenceSource.VERIFIER,
        ),
    ))
    assert rerouted.provider_name == "premium"
    assert rerouted.model_route is not None
    assert rerouted.model_route.route_tier == "premium"
    assert rerouted.model_route.switch_reason == "cache_epoch_refresh"
    assert rerouted.model_route.route_decision_id != (
        first.model_route.route_decision_id)


def test_llm_gateway_keeps_pinned_tier_when_switch_cost_wins() -> None:
    gateway = _gateway()
    first = gateway.route(_request(
        step_id="step-premium",
        signals=StepRoutingSignals(
            step_id="step-premium",
            requires_design_judgement=True,
            cache_epoch="0",
        ),
    ))
    assert first.provider_name == "premium"

    second_context = GatewayContext(
        request_id="request-second-turn",
        tenant_id="tenant-a",
        principal_id="principal-a",
        task_id="task-a",
        session_id="session-a",
        turn_id="turn-b",
    )
    second = gateway.route(LLMGatewayRequest(
        context=second_context,
        metadata={
            "model_routing_plan_id": "coding-default",
            "economy_enabled": True,
            "expected_step_cost_usd": 1.0,
            "expected_cache_rebuild_cost_usd": 2.0,
            "expected_rework_cost_usd": 2.0,
            "step_routing_signals": StepRoutingSignals(
                step_id="step-economy",
                previous_step_status="accepted",
                likely_simple=True,
                cache_epoch="1",
            ).to_dict(),
        },
    ))

    assert second.provider_name == "premium"
    assert second.model_route is not None
    assessment = second.model_route.metadata["switch_assessment"]
    assert isinstance(assessment, Mapping)
    assert assessment["switch_allowed"] is False


def test_switch_cost_uses_gateway_historical_cache_and_rework() -> None:
    metrics = InMemoryGatewayMetrics()
    metrics.record_attempt(_attempt(
        attempt_id="historical-recovery",
        step_id="historical-step",
        tier="premium",
        switch_reason="quality_escalation",
        cache_epoch="1",
        cost=1.0,
        started_at=1.0,
        task_family="repo:history",
        outcome="error",
        recovery_action="retry_scheduled",
        creation_overhead=3.0,
    ))
    gateway = _gateway(metrics=metrics)
    first = gateway.route(_request(
        step_id="step-premium",
        signals=StepRoutingSignals(
            step_id="step-premium",
            requires_design_judgement=True,
            cache_epoch="0",
        ),
    ))
    assert first.provider_name == "premium"
    second_context = GatewayContext(
        request_id="request-history",
        tenant_id="tenant-a",
        principal_id="principal-a",
        task_id="task-a",
        session_id="session-a",
        turn_id="turn-history",
    )
    second = gateway.route(LLMGatewayRequest(
        context=second_context,
        estimated_cost_usd=1.0,
        metadata={
            "model_routing_plan_id": "coding-default",
            "economy_enabled": True,
            "routing_task_family": "repo:history",
            "step_routing_signals": StepRoutingSignals(
                step_id="step-history",
                previous_step_status="accepted",
                likely_simple=True,
                cache_epoch="1",
                task_family="repo:history",
            ).to_dict(),
        },
    ))

    assert second.provider_name == "premium"
    assert second.model_route is not None
    assessment = second.model_route.metadata["switch_assessment"]
    assert isinstance(assessment, Mapping)
    assert assessment["switch_allowed"] is False


def test_llm_gateway_restores_persisted_turn_pin() -> None:
    gateway = _gateway()
    first = gateway.route(_request(
        step_id="step-restore",
        signals=StepRoutingSignals(
            step_id="step-restore",
            previous_step_status="accepted",
            likely_simple=True,
            cache_epoch="0",
            task_family="repo:bug_fix",
        ),
    ))
    assert first.model_route is not None
    pin = TurnModelPin(
        turn_route_key=first.model_route.turn_route_key,
        plan_id="coding-default",
        plan_version="1",
        step_id="step-restore",
        tier="economy",
        model_alias="coding-economy",
        route_decision_id=first.model_route.route_decision_id,
        route_epoch_id=first.model_route.route_epoch_id,
        cache_epoch="0",
        switch_reason="new_turn",
        task_family="repo:bug_fix",
    )
    restored = _gateway()
    restored.restore_turn_model_pin(pin)

    route = restored.route(_request(
        step_id="step-after-resume",
        signals=StepRoutingSignals(
            step_id="step-after-resume",
            requires_design_judgement=True,
            cache_epoch="0",
            task_family="repo:bug_fix",
        ),
    ))

    assert route.provider_name == "cheap"
    assert route.model_route is not None
    assert route.model_route.route_decision_id == pin.route_decision_id


def test_gateway_publishes_route_before_model_stream() -> None:
    gateway = _gateway()
    selected = []
    gateway.set_model_route_callback(selected.append)

    route = gateway.route(_request(
        step_id="step-immediate",
        signals=StepRoutingSignals(
            step_id="step-immediate",
            requires_design_judgement=True,
            cache_epoch="0",
        ),
    ))

    assert route.model_route is not None
    assert selected == [route.model_route]


def test_shadow_routing_records_recommendation_without_changing_model() -> None:
    gateway = _gateway(mode="shadow")

    route = gateway.route(_request(
        step_id="step-shadow",
        signals=StepRoutingSignals(
            step_id="step-shadow",
            requires_design_judgement=True,
            cache_epoch="0",
            task_family="repo:bug_fix",
        ),
    ))

    assert route.provider_name == "cheap"
    assert route.model_route is not None
    assert route.model_route.route_tier == "premium"
    assert route.model_route.metadata["routing_mode"] == "shadow"
    assert route.model_route.metadata["recommended_model_alias"] == (
        "coding-premium")


def test_shadow_mode_can_measure_economy_without_executing_it() -> None:
    gateway = _gateway(mode="shadow")
    context = GatewayContext(
        request_id="request-shadow-economy",
        tenant_id="tenant-a",
        task_id="task-shadow-economy",
        session_id="session-a",
        turn_id="turn-shadow-economy",
    )
    route = gateway.route(LLMGatewayRequest(
        context=context,
        metadata={
            "model_routing_plan_id": "coding-default",
            "routing_task_family": "repo:shadow",
            "step_routing_signals": StepRoutingSignals(
                step_id="step-shadow-economy",
                previous_step_status="accepted",
                likely_simple=True,
                cache_epoch="0",
                task_family="repo:shadow",
            ).to_dict(),
        },
    ))

    assert route.provider_name == "cheap"
    assert route.model_route is not None
    assert route.model_route.route_tier == "economy"
    assert route.model_route.metadata["recommended_model_alias"] == (
        "coding-economy")


def test_economy_autonomy_is_scoped_to_task_family() -> None:
    gateway = _gateway()
    gateway.set_economy_route_enabled(
        "coding-default",
        True,
        task_family="trusted-family",
    )

    def request(turn_id: str, family: str) -> LLMGatewayRequest:
        context = GatewayContext(
            request_id=f"request-{turn_id}",
            tenant_id="tenant-a",
            principal_id="principal-a",
            task_id=f"task-{turn_id}",
            session_id="session-a",
            turn_id=turn_id,
        )
        return LLMGatewayRequest(
            context=context,
            metadata={
                "model_routing_plan_id": "coding-default",
                "routing_task_family": family,
                "step_routing_signals": StepRoutingSignals(
                    step_id="step-1",
                    previous_step_status="accepted",
                    likely_simple=True,
                    cache_epoch="0",
                    task_family=family,
                ).to_dict(),
            },
        )

    trusted = gateway.route(request("turn-trusted", "trusted-family"))
    untrusted = gateway.route(request("turn-untrusted", "other-family"))

    assert trusted.provider_name == "cheap"
    assert untrusted.provider_name == "standard"


def test_autonomy_report_applies_per_family_route_permission() -> None:
    gateway = _gateway()
    promoted = gateway.apply_route_autonomy_report(
        "coding-default",
        RouteAutonomyReport(
            promote=True,
            revoke=False,
            scored_steps=30,
            routed_steps=40,
            distinct_sessions=3,
            score_coverage=0.75,
            acceptable_rate=0.9,
            task_family="trusted-family",
        ),
    )
    revoked = gateway.apply_route_autonomy_report(
        "coding-default",
        RouteAutonomyReport(
            promote=False,
            revoke=True,
            scored_steps=30,
            routed_steps=30,
            distinct_sessions=3,
            score_coverage=1.0,
            acceptable_rate=0.5,
            task_family="risky-family",
        ),
    )

    assert promoted is True
    assert revoked is False


def test_attempt_records_turn_route_identity() -> None:
    gateway = _gateway()
    metrics = InMemoryGatewayMetrics()
    gateway.metrics = metrics
    context = GatewayContext(
        request_id="request-stream",
        tenant_id="tenant-a",
        task_id="task-a",
        session_id="session-a",
        turn_id="turn-stream",
        metadata={
            "model_routing_plan_id": "coding-default",
            "routing_task_family": "repo:bug_fix",
            "step_routing_signals": {
                "step_id": "step-stream",
                "cache_epoch": "0",
                "requires_design_judgement": True,
            },
        },
    )

    async def drain() -> None:
        async for _event in gateway.stream(
            [Message.user("design a migration")],
            context=context,
        ):
            pass

    asyncio.run(drain())
    attempt = metrics.attempts[0]

    assert attempt.routing_plan_id == "coding-default"
    assert attempt.routing_plan_version == "1"
    assert attempt.route_tier == "premium"
    assert attempt.route_decision_id.startswith("route-")
    assert attempt.route_epoch_id.startswith("epoch-")
    assert attempt.switch_reason == "new_turn"
    assert attempt.step_id == "step-stream"
    assert attempt.task_family == "repo:bug_fix"


def test_deterministic_route_prefers_safety_and_can_disable_economy() -> None:
    plan = _plan()
    simple = decide_step_route(
        plan,
        StepRoutingSignals(
            previous_step_status="accepted",
            likely_simple=True,
        ),
        economy_enabled=True,
    )
    unknown = decide_step_route(
        plan,
        StepRoutingSignals(previous_step_status="unscored"),
        economy_enabled=True,
    )
    design = decide_step_route(
        plan,
        StepRoutingSignals(requires_design_judgement=True),
        economy_enabled=True,
    )
    disabled = decide_step_route(
        plan,
        StepRoutingSignals(
            previous_step_status="accepted",
            likely_simple=True,
        ),
        economy_enabled=False,
    )

    assert simple.tier is ModelRouteTier.ECONOMY
    assert unknown.tier is ModelRouteTier.STANDARD
    assert design.tier is ModelRouteTier.PREMIUM
    assert disabled.tier is ModelRouteTier.STANDARD


def test_autonomy_uses_asymmetric_promotion_and_revocation() -> None:
    policy = ModelRoutingAutonomyPolicy(
        minimum_scored_steps=3,
        minimum_sessions=2,
        minimum_score_coverage=1.0,
        promote_acceptable_rate=0.9,
        revoke_minimum_scored_steps=3,
        revoke_acceptable_rate=0.7,
    )
    good = tuple(
        StepRoutingOutcome(
            task_id="task-a",
            step_id=f"step-{index}",
            status=StepScoreStatus.ACCEPTED,
            session_id=f"session-{index % 2}",
            tier=ModelRouteTier.ECONOMY,
            evidence_source=StepEvidenceSource.TEST,
        )
        for index in range(3)
    )
    bad = (
        good[0],
        good[1],
        StepRoutingOutcome(
            task_id="task-a",
            step_id="step-3",
            status=StepScoreStatus.REJECTED,
            session_id="session-1",
            tier=ModelRouteTier.ECONOMY,
            evidence_source=StepEvidenceSource.TEST,
        ),
    )

    promoted = evaluate_route_autonomy(
        good, policy, routed_steps=3)
    revoked = evaluate_route_autonomy(
        bad, policy, routed_steps=3)

    assert promoted.promote
    assert not promoted.revoke
    assert revoked.revoke
    assert not revoked.promote


def test_routing_replay_changes_decisions_without_executing() -> None:
    report = replay_model_routing(
        _plan(),
        (
            RoutingReplayCase(
                step_id="step-1",
                signals=StepRoutingSignals(
                    previous_step_status="accepted",
                    likely_simple=True,
                ),
                observed_tier="standard",
                observed_cost_usd=1.0,
                observed_accepted=True,
            ),
            RoutingReplayCase(
                step_id="step-2",
                signals=StepRoutingSignals(
                    requires_unknown_root_cause=True,
                ),
                observed_tier="premium",
                observed_cost_usd=3.0,
                observed_accepted=True,
            ),
        ),
        economy_enabled=True,
    )

    assert report.changed_steps == 1
    assert report.downgrade_steps == 1
    assert report.quality_risk_steps == 0
    assert report.passed
    assert report.metadata["model_calls"] == 0
    assert report.metadata["tool_calls"] == 0


def test_routing_replay_blocks_failed_step_downgrade() -> None:
    report = replay_model_routing(
        _plan(),
        (
            RoutingReplayCase(
                step_id="failed-step",
                signals=StepRoutingSignals(
                    previous_step_status="accepted",
                    likely_simple=True,
                ),
                observed_tier="standard",
                observed_cost_usd=1.0,
                observed_accepted=False,
            ),
        ),
        economy_enabled=True,
    )
    check = report.evaluation_check()

    assert not report.passed
    assert report.quality_risk_steps == 1
    assert check.name == "routing_replay"
    assert not check.passed


def test_routing_analytics_exposes_step_turn_and_switch_costs() -> None:
    metrics = InMemoryGatewayMetrics()
    attempts = (
        _attempt(
            attempt_id="attempt-1",
            step_id="step-1",
            tier="economy",
            switch_reason="new_turn",
            cache_epoch="0",
            cost=0.2,
            started_at=1.0,
            task_family="repo:test",
        ),
        _attempt(
            attempt_id="attempt-2",
            step_id="step-2",
            tier="premium",
            switch_reason="quality_escalation",
            cache_epoch="1",
            cost=0.8,
            started_at=2.0,
            decision_id="route-2",
            task_family="repo:test",
        ),
    )
    for attempt in attempts:
        metrics.record_attempt(attempt)
    metrics.record_outcome(BusinessOutcome(
        trace_id="trace-a",
        task_id="task-a",
        status=OutcomeStatus.REWORK,
        source=OutcomeSource.CI,
        user_feedback=UserFeedback(accepted=False),
        tenant_id="tenant-a",
    ))
    metrics.record_step_outcome(StepRoutingOutcome(
        task_id="task-a",
        step_id="step-1",
        status=StepScoreStatus.ACCEPTED,
        route_decision_id="route-1",
        tenant_id="tenant-a",
        turn_id="turn-a",
        session_id="session-a",
        task_family="repo:test",
        tier=ModelRouteTier.ECONOMY,
        evidence_source=StepEvidenceSource.TEST,
        return_to_premium=True,
        rework=True,
        cost_usd=0.2,
    ))
    metrics.record_step_outcome(StepRoutingOutcome(
        task_id="task-a",
        step_id="step-2",
        status=StepScoreStatus.REJECTED,
        route_decision_id="route-2",
        tenant_id="tenant-a",
        turn_id="turn-a",
        session_id="session-a",
        task_family="repo:test",
        tier=ModelRouteTier.PREMIUM,
        evidence_source=StepEvidenceSource.TEST,
        return_to_premium=True,
        cost_usd=0.8,
    ))

    report = metrics.routing_analytics()

    assert report.step_score_coverage == 1.0
    assert report.economy_step_acceptance_rate == 1.0
    assert report.return_to_premium_rate == 1.0
    assert report.turn_model_switch_rate == 1.0
    assert report.switch_reason_distribution == {
        "new_turn": 1,
        "quality_escalation": 1,
    }
    assert report.cache_epoch_changes_per_turn == 1.0
    assert report.switch_induced_rework_rate == 1.0
    assert report.cost_per_accepted_step_usd == 0.2
    assert report.cheap_model_false_acceptance_rate == 1.0
    assert report.escalation_recall_rate == 1.0
    assert report.net_cost_after_cache_and_rework_usd == 1.0
    assert report.task_families[0].task_family == "repo:test"
    assert report.task_families[0].step_score_coverage == 1.0


def _attempt(
    *,
    attempt_id: str,
    step_id: str,
    tier: str,
    switch_reason: str,
    cache_epoch: str,
    cost: float,
    started_at: float,
    decision_id: str = "route-1",
    task_family: str = "",
    outcome: str = "completed",
    recovery_action: str = "",
    creation_overhead: float = 0.0,
) -> GatewayAttemptMetrics:
    from krelcode.contracts.gateway_request import GatewayCorrelation

    return GatewayAttemptMetrics(
        correlation=GatewayCorrelation(
            request_id=f"request-{step_id}",
            task_id="task-a",
            tenant_id="tenant-a",
            session_id="session-a",
            turn_id="turn-a",
        ),
        request_reservation_id="request-reservation",
        attempt_id=attempt_id,
        attempt_index=0,
        requested_model="coding-default",
        provider=tier,
        model=f"{tier}-model",
        model_version=f"{tier}-v1",
        adapter_version="test",
        usage_source="provider",
        outcome=outcome,
        started_at=started_at,
        finished_at=started_at + 1.0,
        settlement_status="settled",
        actual_cost_usd=cost,
        recovery_action=recovery_action,
        creation_overhead_usd=creation_overhead,
        route_tier=tier,
        route_decision_id=decision_id,
        route_epoch_id=f"epoch-{decision_id}",
        turn_route_key="tenant-a\0principal-a\0session-a\0turn-a",
        cache_epoch=cache_epoch,
        task_family=task_family,
        switch_reason=switch_reason,
        step_id=step_id,
    )
