"""Provider health adapter backed by the generic circuit breaker."""

from __future__ import annotations

from collections.abc import Callable

from krelcode.contracts.gateway_ports import ProviderHealthPort
from krelcode.core.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitBreakerSnapshot,
    CircuitState,
)
from .quota_models import AdaptiveConcurrencyLimiter


class LocalProviderHealth(ProviderHealthPort):
    """Per-provider circuit breaker with routing statistics.

    Keeps the gateway-facing ``ProviderHealthPort`` API while delegating the
    CLOSED/OPEN/HALF_OPEN transition logic to ``core.circuit_breaker``.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        latency_threshold_ms: float = 0.0,
        clock: object | None = None,
        success_threshold: int = 2,
        recovery_backoff: float = 2.0,
        max_recovery_timeout: float = 300.0,
        flap_window_seconds: float = 60.0,
        half_open_max_calls: int = 1,
        failure_rate_threshold: float = 0.0,
        window_size: int = 0,
        minimum_calls: int = 5,
        adaptive_limiter: AdaptiveConcurrencyLimiter | None = None,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.latency_threshold_ms = max(0.0, float(latency_threshold_ms))
        self._adaptive = adaptive_limiter or AdaptiveConcurrencyLimiter()
        self.adaptive_limiter = self._adaptive
        self._breaker = CircuitBreaker(
            CircuitBreakerConfig(
                failure_threshold=self.failure_threshold,
                recovery_timeout=self.cooldown_seconds,
                recovery_backoff=recovery_backoff,
                max_recovery_timeout=max_recovery_timeout,
                flap_window_seconds=flap_window_seconds,
                success_threshold=success_threshold,
                half_open_max_calls=half_open_max_calls,
                latency_threshold_ms=self.latency_threshold_ms,
                failure_rate_threshold=failure_rate_threshold,
                window_size=window_size,
                minimum_calls=minimum_calls,
            ),
            clock=_coerce_clock(clock),
        )

    def is_available(self, provider: str) -> bool:
        return self._breaker.is_available(_name(provider))

    def record_success(
        self,
        provider: str,
        *,
        latency_ms: float = 0.0,
    ) -> None:
        name = _name(provider)
        self._breaker.record_success(name, latency_ms=latency_ms)
        self._adaptive.record_success(name, latency_ms=latency_ms)

    def record_failure(
        self,
        provider: str,
        error: BaseException,
    ) -> None:
        name = _name(provider)
        self._breaker.record_failure(name, error)
        self._adaptive.record_failure(
            name, error_kind=_failure_kind(error))

    def adaptive_snapshot(self, provider: str) -> dict[str, object]:
        return self._adaptive.snapshot(_name(provider))

    def adaptive_effective_limit(self, provider: str) -> int:
        return self._adaptive.effective_limit(_name(provider))

    def routing_score(self, provider: str) -> tuple[float, float, float]:
        snap = self._breaker.snapshot(_name(provider))
        if snap.attempts <= 0:
            return (1.0, 0.0, 0.0)
        success_rate = snap.successes / snap.attempts
        latency = (
            snap.total_latency_ms / snap.successes
            if snap.successes else 0.0
        )
        failures = float(snap.attempts - snap.successes)
        return (success_rate, latency, failures)

    def routing_signal_at(self, provider: str) -> float:
        return self._breaker.snapshot(_name(provider)).last_observed_at

    def circuit_state(self, provider: str) -> CircuitState:
        return self._breaker.state(_name(provider))

    def circuit_snapshot(self, provider: str) -> CircuitBreakerSnapshot:
        return self._breaker.snapshot(_name(provider))

    def snapshots(self) -> tuple[CircuitBreakerSnapshot, ...]:
        return self._breaker.snapshots()


def _name(provider: str) -> str:
    return str(provider or "").strip()


def _failure_kind(error: BaseException) -> str:
    status = getattr(error, "status", None)
    if status == 429:
        return "rate_limited"
    if isinstance(error, TimeoutError) or "timeout" in type(
        error).__name__.lower():
        return "timeout"
    if isinstance(status, int) and status >= 500:
        return "server_transient"
    if status is None and "network" in str(error).lower():
        return "network_unknown"
    return type(error).__name__.lower()


def _coerce_clock(
    clock: object | None,
) -> Callable[[], float] | None:
    if not callable(clock):
        return None

    def read() -> float:
        value = clock()
        try:
            return float(value)
        except (TypeError, ValueError):
            import time

            return time.monotonic()

    return read


__all__ = ["LocalProviderHealth"]
