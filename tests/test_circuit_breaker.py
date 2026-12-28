"""Tests for the generic core circuit breaker component."""

from __future__ import annotations

import pytest

from krelcode.core.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitOpenError,
    CircuitState,
)
from krelcode.scheduling.gateway.health import LocalProviderHealth


def test_closed_opens_on_consecutive_failures_and_blocks() -> None:
    now = [0.0]
    breaker = CircuitBreaker(
        CircuitBreakerConfig(
            failure_threshold=3,
            recovery_timeout=10.0,
            success_threshold=2,
            half_open_max_calls=1,
        ),
        clock=lambda: now[0],
    )
    assert breaker.state("a") is CircuitState.CLOSED
    assert breaker.try_acquire("a") is True
    breaker.record_success("a", latency_ms=5.0)
    breaker.record_failure("a", RuntimeError("1"))
    breaker.record_failure("a", RuntimeError("2"))
    assert breaker.state("a") is CircuitState.CLOSED
    breaker.record_failure("a", RuntimeError("3"))
    assert breaker.state("a") is CircuitState.OPEN
    assert breaker.is_available("a") is False
    assert breaker.try_acquire("a") is False
    snap = breaker.snapshot("a")
    assert snap.state is CircuitState.OPEN
    assert snap.retry_after_seconds == pytest.approx(10.0)
    assert snap.attempts == 4
    assert snap.successes == 1
    assert snap.failures == 3


def test_half_open_requires_success_threshold_and_reopens_on_failure() -> None:
    now = [0.0]
    breaker = CircuitBreaker(
        CircuitBreakerConfig(
            failure_threshold=1,
            recovery_timeout=5.0,
            success_threshold=2,
            half_open_max_calls=1,
        ),
        clock=lambda: now[0],
    )
    breaker.record_failure("a")
    assert breaker.state("a") is CircuitState.OPEN
    now[0] = 5.0
    assert breaker.state("a") is CircuitState.HALF_OPEN
    assert breaker.is_available("a") is True
    assert breaker.try_acquire("a") is True
    # Only one probe may be in flight in HALF_OPEN.
    assert breaker.try_acquire("a") is False
    breaker.record_success("a")
    assert breaker.state("a") is CircuitState.HALF_OPEN
    assert breaker.try_acquire("a") is True
    breaker.record_success("a")
    assert breaker.state("a") is CircuitState.CLOSED
    assert breaker.is_available("a") is True

    # Another trip within flap window doubles cooldown; failed probe triples.
    breaker.record_failure("a")
    assert breaker.state("a") is CircuitState.OPEN
    now[0] = 14.9
    assert breaker.try_acquire("a") is False
    now[0] = 15.0
    assert breaker.try_acquire("a") is True
    breaker.record_failure("a", RuntimeError("probe failed"))
    assert breaker.state("a") is CircuitState.OPEN
    assert breaker.is_available("a") is False
    now[0] = 34.9
    assert breaker.try_acquire("a") is False
    now[0] = 35.0
    assert breaker.state("a") is CircuitState.HALF_OPEN

def test_release_returns_half_open_probe_without_recording_outcome() -> None:
    now = [0.0]
    breaker = CircuitBreaker(
        CircuitBreakerConfig(
            failure_threshold=1,
            recovery_timeout=1.0,
            success_threshold=1,
            half_open_max_calls=1,
        ),
        clock=lambda: now[0],
    )
    breaker.record_failure("a")
    now[0] = 1.0
    assert breaker.try_acquire("a") is True
    assert breaker.try_acquire("a") is False
    breaker.release("a")
    assert breaker.try_acquire("a") is True
    assert breaker.snapshot("a").half_open_in_flight == 1
    breaker.record_success("a")
    assert breaker.snapshot("a").state is CircuitState.CLOSED


def test_latency_threshold_counts_slow_success_as_failure() -> None:
    now = [0.0]
    breaker = CircuitBreaker(
        CircuitBreakerConfig(
            failure_threshold=2,
            recovery_timeout=30.0,
            success_threshold=1,
            latency_threshold_ms=1000.0,
        ),
        clock=lambda: now[0],
    )
    breaker.record_success("a", latency_ms=1500.0)
    assert breaker.state("a") is CircuitState.CLOSED
    breaker.record_success("a", latency_ms=1500.0)
    assert breaker.state("a") is CircuitState.OPEN
    now[0] = 31.0
    assert breaker.state("a") is CircuitState.HALF_OPEN
    breaker.record_success("a", latency_ms=100.0)
    assert breaker.state("a") is CircuitState.CLOSED
    assert breaker.snapshot("a").failures == 0


def test_failure_rate_window_opens_without_consecutive_failures() -> None:
    now = [0.0]
    breaker = CircuitBreaker(
        CircuitBreakerConfig(
            failure_threshold=100,
            recovery_timeout=5.0,
            success_threshold=1,
            failure_rate_threshold=0.5,
            minimum_calls=4,
            window_size=4,
        ),
        clock=lambda: now[0],
    )
    breaker.record_failure("a")
    breaker.record_success("a")
    breaker.record_failure("a")
    assert breaker.state("a") is CircuitState.CLOSED
    # 2/4 failures reach the 0.5 threshold once minimum_calls is met.
    breaker.record_success("a")
    assert breaker.state("a") is CircuitState.OPEN
    snap = breaker.snapshot("a")
    assert snap.window_attempts == 4
    assert snap.window_failures == 2
    now[0] = 5.0
    assert breaker.state("a") is CircuitState.HALF_OPEN
    breaker.record_success("a")
    assert breaker.state("a") is CircuitState.CLOSED
    assert breaker.snapshot("a").window_attempts == 0


def test_guard_records_success_failure_and_fast_rejects_open() -> None:
    breaker = CircuitBreaker(
        CircuitBreakerConfig(failure_threshold=1, recovery_timeout=60.0))
    with breaker.guard("tool"):
        pass
    assert breaker.state("tool") is CircuitState.CLOSED
    with pytest.raises(RuntimeError):
        with breaker.guard("tool"):
            raise RuntimeError("boom")
    assert breaker.state("tool") is CircuitState.OPEN
    with pytest.raises(CircuitOpenError) as excinfo:
        with breaker.guard("tool"):
            pass
    assert excinfo.value.key == "tool"
    assert excinfo.value.retry_after_seconds > 0


def test_force_open_and_reset_and_key_isolation() -> None:
    breaker = CircuitBreaker(CircuitBreakerConfig(failure_threshold=1))
    breaker.force_open("a")
    assert breaker.state("a") is CircuitState.OPEN
    assert breaker.state("b") is CircuitState.CLOSED
    assert breaker.is_available("b") is True
    breaker.reset("a")
    assert breaker.state("a") is CircuitState.CLOSED
    breaker.force_open("a")
    breaker.force_open("b")
    breaker.reset()
    assert breaker.state("a") is CircuitState.CLOSED
    assert breaker.state("b") is CircuitState.CLOSED


def test_provider_health_adapter_exposes_breaker_state() -> None:
    now = [0.0]
    health = LocalProviderHealth(
        failure_threshold=2,
        cooldown_seconds=10.0,
        latency_threshold_ms=500.0,
        clock=lambda: now[0],
        success_threshold=2,
    )
    health.record_success("p", latency_ms=600.0)
    assert health.is_available("p") is True
    health.record_success("p", latency_ms=600.0)
    assert health.circuit_state("p") is CircuitState.OPEN
    assert health.circuit_snapshot("p").failures == 0
    now[0] = 10.0
    assert health.circuit_state("p") is CircuitState.HALF_OPEN
    health.record_success("p", latency_ms=10.0)
    assert health.circuit_state("p") is CircuitState.HALF_OPEN
    health.record_success("p", latency_ms=10.0)
    assert health.circuit_state("p") is CircuitState.CLOSED
    assert health.routing_score("p")[0] == 1.0
