"""Anti-herd / anti-flapping hardening: single-flight cache and breaker backoff."""

from __future__ import annotations

import asyncio

import pytest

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
from krelcode.decision.llm.retry import StaleCacheProvider
from krelcode.core.messages import Message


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
