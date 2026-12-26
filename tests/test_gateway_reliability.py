"""Gateway-owned retries, error policy and recovery event behavior."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Sequence

import pytest

from krelcode.contracts.gateway_reliability import LLMCallBudget
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.contracts.gateway_reliability import (
    GatewayRecoveryEventKind,
    LLMErrorKind,
)
from krelcode.core.errors import LLMError, LLMHTTPError
from krelcode.core.messages import Message
from krelcode.scheduling.gateway.health import LocalProviderHealth
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.llm_errors import LLMGatewayBudgetExhausted, LLMGatewayContextLengthError
from krelcode.scheduling.gateway.metrics import InMemoryGatewayMetrics
from krelcode.decision.llm.base import EvidenceChannel, LLMEvent, ProviderCapabilities, StreamFinished, TextDelta, ToolSpec
from krelcode.decision.llm.error_policy import classify_llm_error
from krelcode.decision.llm.retry import RetryPolicy, RetryingProvider


class ReliabilityProvider:
    def __init__(
        self,
        name: str,
        *,
        errors: Sequence[BaseException] = (),
        fail_after_text: BaseException | None = None,
        delay: float = 0.0,
    ) -> None:
        self.name = name
        self.model = f"{name}-model"
        self.capabilities = ProviderCapabilities()
        self.errors = list(errors)
        self.fail_after_text = fail_after_text
        self.delay = delay
        self.calls = 0

    async def stream(
        self,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] | None = None,
        *,
        evidence: EvidenceChannel | None = None,
    ) -> AsyncIterator[LLMEvent]:
        self.calls += 1
        if self.errors:
            error = self.errors.pop(0)
            raise error
        if self.delay:
            await asyncio.sleep(self.delay)
        yield TextDelta("ok")
        if self.fail_after_text is not None:
            raise self.fail_after_text
        yield StreamFinished(
            Message.assistant("ok"),
            usage={"input_tokens": 2, "output_tokens": 1},
        )


def _context(
    *,
    budget: LLMCallBudget | None = None,
    cost: float = 0.0,
) -> GatewayContext:
    return GatewayContext(
        request_id="request-reliability",
        tenant_id="tenant-a",
        task_id="task-a",
        metadata={
            "max_output_tokens": 10,
            "estimated_cost_usd": cost,
        },
        call_budget=budget,
    )


async def _drain(
    gateway: LLMGateway,
    context: GatewayContext,
) -> None:
    async for _event in gateway.stream(
        [Message.user("hello")],
        context=context,
    ):
        pass


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (LLMHTTPError(429, "rate limit"), LLMErrorKind.RATE_LIMITED),
        (LLMHTTPError(401, "bad key"), LLMErrorKind.AUTH),
        (LLMHTTPError(403, "forbidden"), LLMErrorKind.PERMISSION),
        (LLMHTTPError(400, "bad request"), LLMErrorKind.INVALID_REQUEST),
        (
            LLMHTTPError(400, "maximum context length exceeded"),
            LLMErrorKind.CONTEXT_LENGTH,
        ),
        (LLMHTTPError(503, "unavailable"), LLMErrorKind.SERVER_TRANSIENT),
        (LLMHTTPError(408, "timeout"), LLMErrorKind.NETWORK_UNKNOWN),
        (LLMError("malformed stream response"), LLMErrorKind.PROTOCOL_ERROR),
        (LLMError("network connection lost"), LLMErrorKind.NETWORK_UNKNOWN),
    ],
)
def test_classify_llm_errors_before_recovery(
    error: BaseException,
    kind: LLMErrorKind,
) -> None:
    assert classify_llm_error(error).kind is kind


def test_committed_response_is_never_retryable_or_fallbackable() -> None:
    classification = classify_llm_error(
        LLMHTTPError(503, "unavailable"),
        committed=True,
    )
    assert classification.retryable is False
    assert classification.fallback_allowed is False
    assert classification.terminal is True


def test_gateway_strips_inner_retrying_provider() -> None:
    inner = ReliabilityProvider(
        "inner",
        errors=[LLMHTTPError(503, "unavailable")],
    )
    wrapped = RetryingProvider(
        inner,
        RetryPolicy(max_retries=3, base_delay=0),
    )
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"inner": wrapped},
        max_attempts_per_target=1,
        metrics=metrics,
    )

    assert gateway.providers["inner"] is inner
    with pytest.raises(LLMHTTPError):
        asyncio.run(_drain(gateway, _context()))

    assert inner.calls == 1
    assert wrapped.retry_count == 0
    assert len(metrics.attempts) == 1
    assert metrics.attempts[0].error_kind == "server_transient"


def test_gateway_inherits_inner_retry_limit_without_nested_retries() -> None:
    inner = ReliabilityProvider(
        "inner",
        errors=[
            LLMHTTPError(503, "unavailable"),
            LLMHTTPError(503, "unavailable"),
            LLMHTTPError(503, "unavailable"),
        ],
    )
    wrapped = RetryingProvider(
        inner,
        RetryPolicy(max_retries=2, base_delay=0),
    )
    metrics = InMemoryGatewayMetrics()

    async def fake_sleep(_delay: float) -> None:
        return None

    gateway = LLMGateway(
        {"inner": wrapped},
        retry_base_delay_seconds=0,
        retry_max_delay_seconds=0,
        sleep=fake_sleep,
        metrics=metrics,
    )
    with pytest.raises(LLMHTTPError):
        asyncio.run(_drain(gateway, _context()))

    assert inner.calls == 3
    assert wrapped.retry_count == 0
    assert len(metrics.attempts) == 3


def test_auth_failure_stops_without_fallback_or_health_removal() -> None:
    primary = ReliabilityProvider(
        "primary",
        errors=[LLMHTTPError(401, "invalid api key")],
    )
    fallback = ReliabilityProvider("fallback")
    health = LocalProviderHealth(failure_threshold=1)
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary, "fallback": fallback},
        default_provider="primary",
        fallback_providers=("fallback",),
        health=health,
        metrics=metrics,
    )

    with pytest.raises(LLMHTTPError):
        asyncio.run(_drain(gateway, _context()))

    assert primary.calls == 1
    assert fallback.calls == 0
    assert health.is_available("primary") is True
    assert metrics.attempts[0].error_kind == "auth"
    assert metrics.attempts[0].recovery_action == "fail"
    assert metrics.recovery_events[0].kind is (
        GatewayRecoveryEventKind.TERMINAL_FAILURE)


def test_context_overflow_is_handed_back_without_model_fallback() -> None:
    primary = ReliabilityProvider(
        "primary",
        errors=[LLMHTTPError(
            400, "maximum context length exceeded")],
    )
    fallback = ReliabilityProvider("fallback")
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary, "fallback": fallback},
        default_provider="primary",
        fallback_providers=("fallback",),
        metrics=metrics,
    )

    with pytest.raises(LLMGatewayContextLengthError):
        asyncio.run(_drain(gateway, _context()))

    assert fallback.calls == 0
    attempt = metrics.attempts[0]
    assert attempt.error_kind == "context_length"
    assert attempt.recovery_action == "compact_context"
    event = metrics.recovery_events[0]
    assert event.action is not None
    assert getattr(event.action, "value", event.action) == "compact_context"


def test_rate_limit_retries_same_target_within_deadline() -> None:
    primary = ReliabilityProvider(
        "primary",
        errors=[LLMHTTPError(
            429, "slow down", headers={"retry-after": "0.01"})],
    )
    fallback = ReliabilityProvider("fallback")
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary, "fallback": fallback},
        default_provider="primary",
        fallback_providers=("fallback",),
        max_attempts_per_target=2,
        retry_base_delay_seconds=0.2,
        sleep=fake_sleep,
        jitter=lambda: 1.0,
        metrics=metrics,
    )
    budget = LLMCallBudget(
        call_id="call-rate-limit",
        deadline_at=time.time() + 30,
        attempts_remaining=3,
        cost_remaining_usd=1.0,
    )

    asyncio.run(_drain(gateway, _context(budget=budget, cost=0.1)))

    assert primary.calls == 2
    assert fallback.calls == 0
    assert delays == [0.2]
    assert len(metrics.attempts) == 2
    assert metrics.attempts[0].error_kind == "rate_limited"
    assert metrics.attempts[0].recovery_action == "retry_same_target"
    assert metrics.attempts[0].attempts_remaining == 2
    assert metrics.attempts[0].cost_remaining_usd == pytest.approx(0.9)
    assert metrics.attempts[0].deadline_at == budget.deadline_at
    assert metrics.attempts[0].call_id == "call-rate-limit"
    assert metrics.recovery_events[0].kind is (
        GatewayRecoveryEventKind.RETRY_SCHEDULED)
    assert metrics.records[0].correlation.call_id == "call-rate-limit"


def test_rate_limit_wait_beyond_deadline_uses_compatible_fallback() -> None:
    primary = ReliabilityProvider(
        "primary",
        errors=[LLMHTTPError(
            429, "slow down", headers={"retry-after": "10"})],
    )
    fallback = ReliabilityProvider("fallback")
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary, "fallback": fallback},
        default_provider="primary",
        fallback_providers=("fallback",),
        max_attempts_per_target=2,
        sleep=fake_sleep,
        metrics=metrics,
    )
    budget = LLMCallBudget(
        call_id="call-deadline",
        deadline_at=time.time() + 1,
        attempts_remaining=3,
    )

    asyncio.run(_drain(gateway, _context(budget=budget)))

    assert primary.calls == 1
    assert fallback.calls == 1
    assert delays == []
    assert metrics.attempts[0].recovery_action == "fallback_target"
    assert any(
        getattr(event.kind, "value", event.kind) == "fallback_selected"
        for event in metrics.recovery_events
    )


def test_attempt_budget_exhaustion_is_explicit() -> None:
    primary = ReliabilityProvider(
        "primary",
        errors=[LLMHTTPError(503, "unavailable")],
    )
    fallback = ReliabilityProvider("fallback")
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary, "fallback": fallback},
        default_provider="primary",
        fallback_providers=("fallback",),
        metrics=metrics,
    )
    budget = LLMCallBudget(
        call_id="call-budget",
        deadline_at=time.time() + 30,
        attempts_remaining=1,
    )

    with pytest.raises(LLMGatewayBudgetExhausted):
        asyncio.run(_drain(gateway, _context(budget=budget)))

    assert primary.calls == 1
    assert fallback.calls == 0
    assert metrics.attempts[0].error_kind == "budget_exhausted"


def test_absolute_deadline_limits_stream_wait() -> None:
    primary = ReliabilityProvider("primary", delay=0.1)
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary},
        stream_idle_timeout_seconds=10,
        metrics=metrics,
    )
    budget = LLMCallBudget(
        call_id="call-deadline-stream",
        deadline_at=time.time() + 0.01,
        attempts_remaining=2,
    )

    with pytest.raises(LLMGatewayBudgetExhausted):
        asyncio.run(_drain(gateway, _context(budget=budget)))

    assert primary.calls == 1
    assert metrics.attempts[0].termination == "deadline_exceeded"


def test_cost_budget_blocks_physical_attempt() -> None:
    primary = ReliabilityProvider("primary")
    gateway = LLMGateway({"primary": primary})
    budget = LLMCallBudget(
        call_id="call-cost",
        deadline_at=time.time() + 30,
        attempts_remaining=2,
        cost_remaining_usd=0.1,
    )

    with pytest.raises(LLMGatewayBudgetExhausted):
        asyncio.run(_drain(
            gateway,
            _context(budget=budget, cost=0.2),
        ))

    assert primary.calls == 0


def test_committed_stream_error_is_terminal_and_execution_known() -> None:
    primary = ReliabilityProvider(
        "primary",
        fail_after_text=LLMHTTPError(503, "stream interrupted"),
    )
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway({"primary": primary}, metrics=metrics)

    with pytest.raises(LLMHTTPError):
        asyncio.run(_drain(gateway, _context()))

    attempt = metrics.attempts[0]
    assert attempt.committed is True
    assert attempt.execution_uncertain is False
    assert attempt.recovery_action == "fail"


def test_health_removal_is_recorded_separately_from_fallback() -> None:
    primary = ReliabilityProvider(
        "primary",
        errors=[LLMHTTPError(503, "unavailable")],
    )
    fallback = ReliabilityProvider("fallback")
    health = LocalProviderHealth(
        failure_threshold=1,
        cooldown_seconds=30,
        clock=lambda: 100.0,
    )
    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary, "fallback": fallback},
        default_provider="primary",
        fallback_providers=("fallback",),
        health=health,
        metrics=metrics,
    )

    asyncio.run(_drain(gateway, _context()))

    kinds = [
        getattr(event.kind, "value", event.kind)
        for event in metrics.recovery_events
    ]
    assert kinds == ["health_removed", "fallback_selected"]
    assert metrics.attempts[0].execution_uncertain is True
    assert metrics.recovery_events[0].execution_uncertain is True
    assert metrics.recovery_events[1].committed is False


def test_gateway_retry_uses_full_jitter_and_respects_retry_after() -> None:
    primary = ReliabilityProvider(
        "primary",
        errors=[LLMHTTPError(
            429, "slow down", headers={"retry-after": "0.02"})],
    )
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    metrics = InMemoryGatewayMetrics()
    gateway = LLMGateway(
        {"primary": primary},
        max_attempts_per_target=2,
        retry_base_delay_seconds=0.2,
        sleep=fake_sleep,
        jitter=lambda: 0.25,
        metrics=metrics,
    )
    budget = LLMCallBudget(
        call_id="call-jitter",
        deadline_at=time.time() + 30,
        attempts_remaining=3,
    )

    asyncio.run(_drain(gateway, _context(budget=budget)))

    assert primary.calls == 2
    assert delays == [0.05]
    assert metrics.attempts[0].recovery_action == "retry_same_target"
