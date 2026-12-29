"""Anti-herd / anti-flapping hardening: single-flight cache and breaker backoff."""

from __future__ import annotations

import asyncio
import time

import pytest

from krelcode.contracts.gateway_decision import GatewayQuota
from krelcode.contracts.gateway_reliability import LLMCallBudget
from krelcode.contracts.gateway_request import GatewayContext
from krelcode.core.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitState,
)
from krelcode.decision.llm.base import (
    ProviderCapabilities,
    StreamFinished,
    TextDelta,
    collect,
)
from krelcode.decision.llm.retry import (
    StaleCacheProvider,
    retry_after_jittered_delay,
)
from krelcode.core.errors import LLMHTTPError
from krelcode.core.messages import Message
from krelcode.scheduling.gateway.llm import LLMGateway
from krelcode.scheduling.gateway.quota import InMemoryGatewayQuota
from krelcode.scheduling.gateway.quota_models import AdaptiveConcurrencyLimiter
from krelcode.scheduling.bootstrap.composition.providers import (
    build_scoped_llm_gateway,
    response_cache_of,
)
from krelcode.decision.llm.cache import ResponseCache


class _SlowProvider:
    name = "slow"
    model = "slow-model"
    capabilities = ProviderCapabilities()

    def __init__(self) -> None:
        self.calls = 0
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def stream(self, messages, tools=None):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        yield TextDelta("answer")
        yield StreamFinished(
            Message.assistant("answer"),
            finish_reason="stop",
            usage={},
        )


def test_circuit_breaker_exponential_cooldown_and_stable_reset() -> None:
    now = [0.0]
    breaker = CircuitBreaker(
        CircuitBreakerConfig(
            failure_threshold=1,
            recovery_timeout=5.0,
            recovery_backoff=2.0,
            max_recovery_timeout=12.0,
            flap_window_seconds=60.0,
            success_threshold=1,
        ),
        clock=lambda: now[0],
    )
    breaker.record_failure("p")
    first = breaker.snapshot("p")
    assert first.effective_recovery_timeout == 5.0
    assert first.consecutive_opens == 1

    now[0] = 5.0
    assert breaker.try_acquire("p") is True
    breaker.record_failure("p")
    second = breaker.snapshot("p")
    assert second.effective_recovery_timeout == 10.0
    assert second.consecutive_opens == 2
    now[0] = 14.9
    assert breaker.try_acquire("p") is False
    now[0] = 15.0
    assert breaker.try_acquire("p") is True
    breaker.record_failure("p")
    third = breaker.snapshot("p")
    assert third.effective_recovery_timeout == 12.0
    assert third.consecutive_opens == 3

    now[0] = 27.0
    assert breaker.try_acquire("p") is True
    breaker.record_success("p")
    assert breaker.state("p") is CircuitState.CLOSED
    # A new failure long after stabilization resets the flap counter.
    now[0] = 100.0
    breaker.record_failure("p")
    reset = breaker.snapshot("p")
    assert reset.consecutive_opens == 1
    assert reset.effective_recovery_timeout == 5.0


def test_half_open_requires_two_successes_by_default() -> None:
    now = [0.0]
    breaker = CircuitBreaker(
        CircuitBreakerConfig(failure_threshold=1, recovery_timeout=1.0),
        clock=lambda: now[0],
    )
    breaker.record_failure("p")
    now[0] = 1.0
    assert breaker.state("p") is CircuitState.HALF_OPEN
    breaker.record_success("p")
    assert breaker.state("p") is CircuitState.HALF_OPEN
    breaker.record_success("p")
    assert breaker.state("p") is CircuitState.CLOSED


def test_stale_cache_provider_single_flight_coalesces_same_request() -> None:
    async def scenario() -> tuple[int, list[str]]:
        inner = _SlowProvider()
        provider = StaleCacheProvider(inner)
        messages = [Message.user("same prompt")]

        async def call() -> str:
            result = await collect(provider, messages)
            return str(result.message.content)

        first = asyncio.create_task(call())
        await asyncio.wait_for(inner.started.wait(), timeout=1)
        second = asyncio.create_task(call())
        await asyncio.sleep(0.01)
        assert inner.calls == 1
        inner.release.set()
        values = await asyncio.gather(first, second)
        return inner.calls, list(values)

    calls, values = asyncio.run(scenario())
    assert calls == 1
    assert values == ["answer", "answer"]


def test_stale_cache_provider_does_not_coalesce_different_requests() -> None:
    async def scenario() -> int:
        inner = _SlowProvider()
        inner.release.set()
        provider = StaleCacheProvider(inner)
        await asyncio.gather(
            collect(provider, [Message.user("prompt a")]),
            collect(provider, [Message.user("prompt b")]),
        )
        return inner.calls

    assert asyncio.run(scenario()) == 2


def test_retry_after_adds_positive_spread_only_when_it_dominates() -> None:
    assert retry_after_jittered_delay(1.0, 8.0, 0.0) == 8.0
    assert retry_after_jittered_delay(1.0, 8.0, 1.0) == pytest.approx(8.8)
    # Jittered backoff already exceeds Retry-After: keep the jittered value.
    assert retry_after_jittered_delay(10.0, 2.0, 0.5) == 5.0


def test_shared_limiter_staggers_retry_slots_per_provider() -> None:
    limiter = AdaptiveConcurrencyLimiter()
    first = limiter.reserve_retry_delay("p", 5.0, now=100.0)
    second = limiter.reserve_retry_delay("p", 5.0, now=100.0)
    third = limiter.reserve_retry_delay("p", 5.0, now=100.0)
    other = limiter.reserve_retry_delay("q", 5.0, now=100.0)
    assert first == 5.0
    assert second == pytest.approx(5.5)
    assert third == pytest.approx(6.0)
    assert other == 5.0
    # Long after the gate expires the first slot gets its plain delay again.
    assert limiter.reserve_retry_delay("p", 5.0, now=200.0) == 5.0


class _AlternatingRateLimitProvider:
    name = "primary"
    model = "primary-model"
    capabilities = ProviderCapabilities()

    def __init__(self) -> None:
        self.calls = 0

    async def stream(self, messages, tools=None):
        self.calls += 1
        if self.calls % 2 == 1:
            raise LLMHTTPError(
                429, "slow down", headers={"retry-after": "5"})
        yield TextDelta("ok")
        yield StreamFinished(
            Message.assistant("ok"),
            finish_reason="stop",
            usage={},
        )


def test_agents_sharing_quota_do_not_retry_rate_limit_in_lockstep() -> None:
    """Two scoped agents share quota/limiter and must get distinct retry slots."""
    limiter = AdaptiveConcurrencyLimiter(
        min_concurrency=1, initial_concurrency=4, max_concurrency=4)
    quota = InMemoryGatewayQuota(
        GatewayQuota(
            max_concurrent=8,
            max_requests_per_minute=100,
            max_tokens_per_minute=100_000,
        ),
        adaptive_limiter=limiter,
        clock=lambda: 100.0,
    )
    provider = _AlternatingRateLimitProvider()
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    def build_gateway() -> LLMGateway:
        return LLMGateway(
            {"primary": provider},
            default_provider="primary",
            quota=quota,
            clock=lambda: 100.0,
            sleep=fake_sleep,
            jitter=lambda: 1.0,
            max_total_attempts=3,
            max_attempts_per_target=2,
            retry_base_delay_seconds=1.0,
            retry_max_delay_seconds=30.0,
        )

    context = GatewayContext(
        request_id="request-herd",
        task_id="task-a",
        metadata={"max_output_tokens": 10, "estimated_cost_usd": 0.0},
        call_budget=LLMCallBudget(
            call_id="call-herd",
            deadline_at=time.time() + 30,
            attempts_remaining=4,
            cost_remaining_usd=1.0,
        ),
    )

    async def drain(gateway: LLMGateway) -> None:
        async for _event in gateway.stream(
            [Message.user("hello")], context=context):
            pass

    async def scenario() -> None:
        await drain(build_gateway())
        await drain(build_gateway())

    asyncio.run(scenario())
    assert provider.calls == 4
    assert len(delays) == 2
    # 5s Retry-After + 10% positive jitter = 5.5s; next shared slot +10% stagger.
    assert delays[0] == pytest.approx(5.5)
    assert delays[1] == pytest.approx(6.05)
    assert delays[1] > delays[0]


def test_scoped_gateway_agents_share_exact_request_single_flight_and_cache() -> None:
    async def scenario() -> tuple[int, int, list[str]]:
        cache = ResponseCache(max_entries=32, ttl_seconds=60.0)
        quota = InMemoryGatewayQuota(
            GatewayQuota(
                max_concurrent=8,
                max_requests_per_minute=100,
                max_tokens_per_minute=100_000,
            ),
            adaptive_limiter=AdaptiveConcurrencyLimiter(),
        )
        first_inner = _SlowProvider()
        second_inner = _SlowProvider()
        first_gateway = build_scoped_llm_gateway(
            "slow", first_inner, quota=quota, response_cache=cache)
        second_gateway = build_scoped_llm_gateway(
            "slow", second_inner, quota=quota, response_cache=cache)
        assert response_cache_of(first_gateway) is cache
        assert response_cache_of(second_gateway) is cache
        messages = [Message.user("shared background work")]

        first = asyncio.create_task(
            collect(first_gateway, messages))
        await asyncio.wait_for(first_inner.started.wait(), timeout=1)
        second = asyncio.create_task(
            collect(second_gateway, messages))
        await asyncio.sleep(0.01)
        assert first_inner.calls == 1
        assert second_inner.calls == 0
        first_inner.release.set()
        results = await asyncio.gather(first, second)
        values = [str(result.message.content) for result in results]
        return first_inner.calls, second_inner.calls, values

    first_calls, second_calls, values = asyncio.run(scenario())
    assert first_calls == 1
    assert second_calls == 0
    assert values == ["answer", "answer"]


def test_opt_in_fresh_hit_serves_cached_answer_without_expiring_provider() -> None:
    async def scenario() -> tuple[int, list[str]]:
        inner = _SlowProvider()
        inner.release.set()
        cache = ResponseCache(max_entries=8, ttl_seconds=60.0)
        provider = StaleCacheProvider(inner, cache, fresh_hits=True)
        messages = [Message.user("repeatable background prompt")]
        first = await collect(provider, messages)
        second = await collect(provider, messages)
        return inner.calls, [
            str(first.message.content),
            str(second.message.content),
        ]

    calls, values = asyncio.run(scenario())
    assert calls == 1
    assert values == ["answer", "answer"]
