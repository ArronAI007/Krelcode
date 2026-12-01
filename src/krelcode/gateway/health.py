"""Local provider health state for health-aware gateway fallback."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from ..contracts.gateway import ProviderHealthPort


@dataclass
class _ProviderState:
    failures: int = 0
    unavailable_until: float = 0.0


class LocalProviderHealth(ProviderHealthPort):
    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        clock: object | None = None,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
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

    def record_success(self, provider: str) -> None:
        with self._lock:
            self._states[str(provider or "").strip()] = _ProviderState()

    def record_failure(
        self,
        provider: str,
        error: BaseException,
    ) -> None:
        name = str(provider or "").strip()
        with self._lock:
            state = self._states.setdefault(name, _ProviderState())
            state.failures += 1
            if state.failures >= self.failure_threshold:
                state.unavailable_until = (
                    self._now() + self.cooldown_seconds)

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
