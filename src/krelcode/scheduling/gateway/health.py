"""Local provider health state for health-aware gateway fallback."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from krelcode.contracts.gateway_ports import ProviderHealthPort


@dataclass
class _ProviderState:
    consecutive_failures: int = 0
    attempts: int = 0
    successes: int = 0
    total_latency_ms: float = 0.0
    unavailable_until: float = 0.0
    last_observed_at: float = 0.0


class LocalProviderHealth(ProviderHealthPort):
    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        latency_threshold_ms: float = 0.0,
        clock: object | None = None,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.latency_threshold_ms = max(0.0, float(latency_threshold_ms))
        self._clock = clock
        self._states: dict[str, _ProviderState] = {}
        self._lock = threading.RLock()

    def is_available(self, provider: str) -> bool:
        name = str(provider or "").strip()
        with self._lock:
            state = self._states.get(name)
            if state is None:
                return True
            return self._now() >= state.unavailable_until

    def record_success(
        self,
        provider: str,
        *,
        latency_ms: float = 0.0,
    ) -> None:
        with self._lock:
            state = self._states.setdefault(
                str(provider or "").strip(), _ProviderState())
            state.attempts += 1
            state.successes += 1
            state.total_latency_ms += max(0.0, float(latency_ms))
            slow = (
                self.latency_threshold_ms > 0
                and float(latency_ms) > self.latency_threshold_ms
            )
            if slow:
                state.consecutive_failures += 1
                if state.consecutive_failures >= self.failure_threshold:
                    state.unavailable_until = (
                        self._now() + self.cooldown_seconds)
            else:
                state.consecutive_failures = 0
                state.unavailable_until = 0.0
            state.last_observed_at = self._now()

    def record_failure(
        self,
        provider: str,
        error: BaseException,
    ) -> None:
        name = str(provider or "").strip()
        with self._lock:
            state = self._states.setdefault(name, _ProviderState())
            state.consecutive_failures += 1
            state.attempts += 1
            state.last_observed_at = self._now()
            if state.consecutive_failures >= self.failure_threshold:
                state.unavailable_until = (
                    self._now() + self.cooldown_seconds)

    def routing_score(self, provider: str) -> tuple[float, float, float]:
        name = str(provider or "").strip()
        with self._lock:
            state = self._states.get(name)
            if state is None or state.attempts <= 0:
                return (1.0, 0.0, 0.0)
            success_rate = state.successes / state.attempts
            latency = (
                state.total_latency_ms / state.successes
                if state.successes else 0.0
            )
            failures = float(state.attempts - state.successes)
            return (success_rate, latency, failures)

    def routing_signal_at(self, provider: str) -> float:
        name = str(provider or "").strip()
        with self._lock:
            state = self._states.get(name)
            return state.last_observed_at if state is not None else 0.0

    def _now(self) -> float:
        if callable(self._clock):
            value = self._clock()
            try:
                return float(value)
            except (TypeError, ValueError):
                pass
        import time
        return time.monotonic()


__all__ = ["LocalProviderHealth"]
