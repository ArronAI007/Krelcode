"""P1 priority-aware quota reservation and degradation ordering."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from krelcode.contracts.application import (
    ApplicationRequestFactory,
    TaskBudget,
)
from krelcode.contracts.capacity import resolve_scheduling_class
from krelcode.contracts.gateway_decision import QuotaReservationDenied, TenantQuota
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.contracts.gateway_routing_policy import StepRoutingSignals
from krelcode.contracts.runtime_task import RuntimeTask, TaskPriority
from krelcode.decision.agent.turn.assemble.budget import BudgetLedger
from krelcode.decision.agent.turn.entry.query_executor import LoopTurnExecutor
from krelcode.decision.agent.turn.model.gateway_route_turn import (
    GatewayRouteTurnMixin,
)
from krelcode.scheduling.bootstrap.composition.providers import (
    build_gateway_quota,
)
from krelcode.scheduling.gateway.quota import InMemoryTenantQuota


class _Provider:
    def set_context(self, context: GatewayContext) -> None:
        self.context = context


def test_gateway_context_carries_priority_and_scheduling_class() -> None:
    context = GatewayContext(
        request_id="r1",
        priority="high",
        scheduling_class="interactive",
    )
    assert context.priority == "high"
    assert context.scheduling_class == "interactive"
    assert context.as_dict()["priority"] == "high"
    assert context.as_dict()["scheduling_class"] == "interactive"


def test_resolve_scheduling_class_maps_priority_and_parent() -> None:
    assert resolve_scheduling_class(TaskPriority.URGENT) is (
        resolve_scheduling_class(TaskPriority.HIGH))
    assert resolve_scheduling_class(
        TaskPriority.HIGH).value == "interactive"
    assert resolve_scheduling_class(
        TaskPriority.LOW).value == "background"
    assert resolve_scheduling_class(
        TaskPriority.NORMAL,
        metadata={"scheduling_class": "background"},
    ).value == "background"
    assert resolve_scheduling_class(
        TaskPriority.NORMAL, parent_task_id="parent-1"
    ).value == "background"


def test_background_reserve_cannot_consume_high_priority_headroom() -> None:
    quota = InMemoryTenantQuota(
        TenantQuota(
            max_concurrent=2,
            max_requests_per_minute=10,
            max_tokens_per_minute=100,
        ),
        priority_reserve_ratio=0.5,
    )
    first = quota.reserve(
        "local",
        tokens=10,
        layer="llm",
        priority="low",
        scheduling_class="background",
    )
    assert first.allowed
    assert first.metadata["priority_reserve_applied"] is True
    assert first.metadata["priority"] == "low"
    assert first.metadata["scheduling_class"] == "background"

    denied = quota.reserve(
        "local",
        tokens=10,
        layer="llm",
        priority="low",
        scheduling_class="background",
    )
    assert not denied.allowed
    assert "低优先级任务并发配额受限" in denied.reason
    assert denied.metadata["priority_reserve_applied"] is True

    # Normal/high priority may use the reserved headroom.
    high = quota.reserve(
        "local",
        tokens=10,
        layer="llm",
        priority="high",
        scheduling_class="interactive",
    )
    assert high.allowed
    assert high.metadata["priority_reserve_applied"] is False

    # Both slots are now occupied; even high priority is denied.
    full = quota.reserve(
        "local",
        tokens=10,
        layer="llm",
        priority="urgent",
        scheduling_class="interactive",
    )
    assert not full.allowed
    assert "租户并发配额已耗尽" in full.reason


def test_background_request_and_token_windows_respect_priority_reserve() -> None:
    request_quota = InMemoryTenantQuota(
        TenantQuota(
            max_concurrent=10,
            max_requests_per_minute=4,
            max_tokens_per_minute=100_000,
        ),
        priority_reserve_ratio=0.5,
    )
    for _ in range(2):
        assert request_quota.reserve(
            "local",
            tokens=10,
            layer="llm",
            priority="low",
            scheduling_class="background",
        ).allowed
    denied = request_quota.reserve(
        "local",
        tokens=10,
        layer="llm",
        priority="low",
        scheduling_class="background",
    )
    assert not denied.allowed
    assert "低优先级任务请求速率受限" in denied.reason

    token_quota = InMemoryTenantQuota(
        TenantQuota(
            max_concurrent=10,
            max_requests_per_minute=20,
            max_tokens_per_minute=1000,
        ),
        priority_reserve_ratio=0.5,
    )
    assert token_quota.reserve(
        "local",
        tokens=500,
        layer="llm",
        priority="low",
        scheduling_class="background",
    ).allowed
    denied_token = token_quota.reserve(
        "local",
        tokens=1,
        layer="llm",
        priority="normal",
        scheduling_class="background",
    )
    assert not denied_token.allowed
    assert "低优先级任务 token 速率受限" in denied_token.reason
    high = token_quota.reserve(
        "local",
        tokens=500,
        layer="llm",
        priority="high",
        scheduling_class="interactive",
    )
    assert high.allowed
    assert token_quota.reserve(
        "local",
        tokens=1,
        layer="llm",
        priority="high",
        scheduling_class="interactive",
    ).allowed is False


def test_priority_reserve_disabled_preserves_old_quota_behavior() -> None:
    quota = InMemoryTenantQuota(
        TenantQuota(max_concurrent=1, max_requests_per_minute=10),
        priority_reserve_ratio=0.0,
    )
    first = quota.reserve(
        "local", tokens=0, layer="llm",
        priority="low", scheduling_class="background",
    )
    second = quota.reserve(
        "local", tokens=0, layer="llm",
        priority="low", scheduling_class="background",
    )
    assert first.allowed
    assert not second.allowed
    assert "租户并发配额已耗尽" in second.reason


def test_build_gateway_quota_parses_priority_reserve_ratio() -> None:
    quota = build_gateway_quota({
        "gateway": {"quota": {"priority_reserve_ratio": 0.35}},
    })
    assert isinstance(quota, InMemoryTenantQuota)
    assert quota.priority_reserve_ratio == 0.35


class _DegradeHost(GatewayRouteTurnMixin):
    def __init__(
        self,
        *,
        tokens: int,
        priority: str = "normal",
        scheduling_class: str = "normal",
    ) -> None:
        self.budget_ledger = BudgetLedger(TaskBudget(max_tokens=1_000))
        self.budget_ledger.set_tokens(tokens)
        self.dependencies = SimpleNamespace(llm=_Provider())
        self.routing_tracker = SimpleNamespace(
            signals=lambda step: StepRoutingSignals(step_id="step-1"),
            cache_epoch="0",
            task_family="",
        )
        self.application_request = SimpleNamespace(
            budget=TaskBudget(max_tokens=1_000), metadata={})
        self.runtime_state = SimpleNamespace(turn=SimpleNamespace(
            current_priority=priority,
            current_scheduling_class=scheduling_class,
        ))
        self._current_turn_id = "turn-1"
        self.current_call_id = "call-1"
        self._turn_tool_context = SimpleNamespace(
            runtime=SimpleNamespace(session_id="session-1"))
        self.observability_trace_context = None
        self._last_gateway_route_decision_id = ""
        self._routing_persist_scheduled = False
        self._routing_persistence_tasks = set()

    def usage_attribution(self):
        from krelcode.contracts.attribution import UsageAttribution
        return UsageAttribution(tenant_id="local", principal_id="local")


@pytest.mark.parametrize(
    ("priority", "scheduling_class", "tokens", "expected_degraded", "reason"),
    [
        ("low", "background", 501, True,
         "low_priority_token_budget_degradation"),
        ("normal", "background", 501, True,
         "low_priority_token_budget_degradation"),
        ("normal", "normal", 501, False, ""),
        ("high", "interactive", 501, False, ""),
        ("normal", "normal", 701, True,
         "token_budget_over_70_percent"),
    ],
)
def test_degradation_is_priority_aware(
    priority: str,
    scheduling_class: str,
    tokens: int,
    expected_degraded: bool,
    reason: str,
) -> None:
    host = _DegradeHost(
        tokens=tokens,
        priority=priority,
        scheduling_class=scheduling_class,
    )
    host._apply_model_routing_context(1)
    context = host.dependencies.llm.context
    assert context.priority == priority
    assert context.scheduling_class == scheduling_class
    if expected_degraded:
        assert context.metadata["route_switch_reason"] == reason
        assert context.metadata["step_routing_signals"]["budget_pressure"] is True
        assert context.metadata["economy_enabled"] is True
    else:
        assert "route_switch_reason" not in context.metadata
        assert context.metadata["step_routing_signals"]["budget_pressure"] is False


def test_loop_turn_executor_binds_task_priority_and_scheduling_class() -> None:
    class FakeTurn:
        def __init__(self) -> None:
            self.bound: dict[str, object] = {}

        def bind_session(self, session_id: object) -> None:
            self.session_id = session_id

        def bind_call_context(
            self,
            call_id: str,
            *,
            task_id: str = "",
            business_task_id: str = "",
            runtime_execution_id: str = "",
            parent_task_id: str = "",
            priority: str = "",
            scheduling_class: str = "",
        ) -> None:
            if priority or scheduling_class:
                self.bound = {
                    "call_id": call_id,
                    "task_id": task_id,
                    "priority": priority,
                    "scheduling_class": scheduling_class,
                }

        def bind_runtime_identity(self, identity: object) -> None:
            self.identity = identity

        def bind_environment(self, environment: object) -> None:
            self.environment = environment

        def validate_harness_release(self, release: object) -> None:
            return None

        def validate_sandbox_binding(
            self,
            sandbox: object,
            environment: object = None,
        ) -> None:
            return None

        async def run_turn(self, message: str, **kwargs: object) -> str:
            return "done"

    application = ApplicationRequestFactory.from_input_source(
        "headless", goal="low priority work")
    task = RuntimeTask(
        turn_id="turn-1",
        message="low priority work",
        application=application,
        task_id="task-1",
        priority=TaskPriority.LOW,
    )
    fake = FakeTurn()
    result = asyncio.run(LoopTurnExecutor(fake).execute(task))  # type: ignore[arg-type]
    assert result == "done"
    assert fake.bound["priority"] == "low"
    assert fake.bound["scheduling_class"] == "background"
