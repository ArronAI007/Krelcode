"""Internal state models shared by quota admission and settlement."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import threading
from typing import Callable, Mapping

from krelcode.contracts.gateway_decision import QuotaReservation


@dataclass(frozen=True)
class _UsageSample:
    at: float
    requests: int
    tokens: int
    cost_usd: float
    task_id: str = ""
    reservation_id: str = ""


@dataclass
class _GatewayWindow:
    active: int = 0
    samples: deque[_UsageSample] | None = None
    reservations: dict[str, QuotaReservation] | None = None

    def __post_init__(self) -> None:
        if self.samples is None:
            self.samples = deque()
        if self.reservations is None:
            self.reservations = {}


@dataclass(frozen=True)
class _ProviderSample:
    at: float
    tokens: int
    reservation_id: str = ""


@dataclass
class _ProviderWindow:
    samples: deque[_ProviderSample] = field(default_factory=deque)


@dataclass
class _AdaptiveState:
    limit: int
    active: int = 0
    successes: int = 0
    consecutive_successes: int = 0
    rate_limit_events: int = 0
    timeout_events: int = 0
    error_events: int = 0
    total_latency_ms: float = 0.0
    congestion_rejections: int = 0
    last_failure_kind: str = ""


class AdaptiveConcurrencyLimiter:
    """AIMD provider concurrency controller based on 429/timeout/RTT feedback."""

    _DECREASE_KINDS = frozenset({
        "rate_limited", "timeout", "network_unknown", "server_transient",
    })

    def __init__(
        self,
        *,
        enabled: bool = True,
        min_concurrency: int = 1,
        initial_concurrency: int = 2,
        max_concurrency: int = 8,
        increase_after_successes: int = 3,
        decrease_factor: float = 0.5,
    ) -> None:
        self.enabled = bool(enabled)
        self.min_concurrency = max(1, int(min_concurrency))
        self.max_concurrency = max(
            self.min_concurrency, int(max_concurrency))
        self.initial_concurrency = min(
            self.max_concurrency,
            max(self.min_concurrency, int(initial_concurrency)),
        )
        self.increase_after_successes = max(
            1, int(increase_after_successes))
        self.decrease_factor = min(
            0.95, max(0.1, float(decrease_factor)))
        self._states: dict[str, _AdaptiveState] = {}
        # Shared per-provider retry not-before timestamps.  All gateways that
        # share this limiter (including per-agent scoped gateways) coordinate
        # retry starts so concurrent Retry-After waits do not stampede.
        self._retry_not_before: dict[str, float] = {}
        self._retry_lock = threading.RLock()

    def reserve_retry_delay(
        self,
        provider: str,
        delay_seconds: float,
        *,
        now: float,
    ) -> float:
        """Return a staggered retry delay for a provider-wide retry slot.

        The first retry keeps its jittered delay.  Concurrent retries are
        scheduled strictly after the previous slot with a bounded stagger
        (5%-10% of the base delay, 50ms..1s) so a burst of agents hitting the
        same rate limit does not retry in lockstep.
        """
        requested = max(0.0, float(delay_seconds))
        name = str(provider or "").strip()
        if not name:
            return requested
        stagger = min(1.0, max(0.05, requested * 0.1))
        current = float(now)
        with self._retry_lock:
            upcoming = self._retry_not_before.get(name, 0.0)
            if upcoming <= current:
                self._retry_not_before[name] = current + requested + stagger
                return requested
            scheduled = max(current + requested, upcoming)
            self._retry_not_before[name] = scheduled + stagger
            return scheduled - current

    def _state(self, provider: str) -> _AdaptiveState:
        name = str(provider or "").strip()
        state = self._states.get(name)
        if state is None:
            state = _AdaptiveState(limit=self.initial_concurrency)
            self._states[name] = state
        return state

    def effective_limit(self, provider: str) -> int:
        if not self.enabled:
            return self.max_concurrency
        return self._state(provider).limit

    def available(self, provider: str) -> bool:
        if not self.enabled:
            return True
        state = self._state(provider)
        return state.active < state.limit

    def try_acquire(self, provider: str) -> bool:
        if not self.enabled:
            return True
        state = self._state(provider)
        if state.active >= state.limit:
            state.congestion_rejections += 1
            return False
        state.active += 1
        return True

    def release(self, provider: str) -> None:
        if not self.enabled:
            return
        state = self._states.get(str(provider or "").strip())
        if state is not None and state.active > 0:
            state.active -= 1

    def record_success(
        self,
        provider: str,
        *,
        latency_ms: float = 0.0,
    ) -> None:
        if not self.enabled:
            return
        state = self._state(provider)
        state.successes += 1
        state.consecutive_successes += 1
        state.total_latency_ms += max(0.0, float(latency_ms))
        if (
            state.consecutive_successes
            >= self.increase_after_successes
            and state.limit < self.max_concurrency
        ):
            state.limit = min(self.max_concurrency, state.limit + 1)
            state.consecutive_successes = 0

    def record_failure(
        self,
        provider: str,
        *,
        error_kind: str = "",
    ) -> None:
        if not self.enabled:
            return
        state = self._state(provider)
        kind = str(error_kind or "").strip().lower()
        state.error_events += 1
        state.consecutive_successes = 0
        state.last_failure_kind = kind
        if kind == "rate_limited":
            state.rate_limit_events += 1
        if kind == "timeout":
            state.timeout_events += 1
        if kind in self._DECREASE_KINDS:
            decreased = int(state.limit * self.decrease_factor)
            state.limit = max(self.min_concurrency, decreased)

    def snapshot(self, provider: str) -> dict[str, object]:
        name = str(provider or "").strip()
        state = self._states.get(name)
        if state is None:
            state = _AdaptiveState(limit=self.initial_concurrency)
        avg_latency = (
            state.total_latency_ms / state.successes
            if state.successes else 0.0
        )
        return {
            "provider": name,
            "enabled": self.enabled,
            "effective_limit": (
                self.max_concurrency if not self.enabled else state.limit),
            "min_concurrency": self.min_concurrency,
            "max_concurrency": self.max_concurrency,
            "active": state.active,
            "successes": state.successes,
            "consecutive_successes": state.consecutive_successes,
            "rate_limit_events": state.rate_limit_events,
            "timeout_events": state.timeout_events,
            "error_events": state.error_events,
            "avg_latency_ms": avg_latency,
            "congestion_rejections": state.congestion_rejections,
            "last_failure_kind": state.last_failure_kind,
        }


class ProviderRateLimiter:
    """Provider-scoped sliding-window RPM/TPM limiter (personal quota)."""

    def __init__(
        self,
        *,
        max_requests_per_minute: int = 0,
        max_tokens_per_minute: int = 0,
        window_seconds: float = 60.0,
        limits: Mapping[str, tuple[int, int]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.max_requests_per_minute = max(0, int(max_requests_per_minute))
        self.max_tokens_per_minute = max(0, int(max_tokens_per_minute))
        self.window_seconds = max(1.0, float(window_seconds))
        self._limits = {
            str(name): (max(0, int(req)), max(0, int(tok)))
            for name, (req, tok) in (limits or {}).items()
        }
        self._clock = clock
        self._windows: dict[str, _ProviderWindow] = {}

    def limits_for(self, provider: str) -> tuple[int, int]:
        name = str(provider or "").strip()
        return self._limits.get(
            name,
            (self.max_requests_per_minute, self.max_tokens_per_minute),
        )

    def check(
        self,
        provider: str,
        tokens: int,
        *,
        now: float,
    ) -> tuple[bool, int | None, str]:
        name = str(provider or "").strip()
        max_requests, max_tokens = self.limits_for(name)
        if not name or (max_requests <= 0 and max_tokens <= 0):
            return True, None, ""
        window = self._windows.setdefault(name, _ProviderWindow())
        self._prune(window.samples, now)
        requests = len(window.samples)
        used_tokens = sum(item.tokens for item in window.samples)
        if max_requests > 0 and requests + 1 > max_requests:
            return False, 0, (
                f"provider {name} 请求速率配额已耗尽")
        if max_tokens > 0 and used_tokens + max(0, int(tokens)) > max_tokens:
            return False, max(0, max_tokens - used_tokens), (
                f"provider {name} token 速率配额已耗尽")
        remaining = max(
            0,
            max_tokens - used_tokens - max(0, int(tokens))
            if max_tokens > 0 else 0,
        )
        return True, remaining, ""

    def record(
        self,
        provider: str,
        tokens: int,
        reservation_id: str,
        *,
        now: float,
    ) -> None:
        name = str(provider or "").strip()
        if not name:
            return
        max_requests, max_tokens = self.limits_for(name)
        if max_requests <= 0 and max_tokens <= 0:
            return
        window = self._windows.setdefault(name, _ProviderWindow())
        window.samples.append(_ProviderSample(
            at=now,
            tokens=max(0, int(tokens)),
            reservation_id=str(reservation_id or ""),
        ))

    def settle(
        self,
        provider: str,
        reservation_id: str,
        actual_tokens: int,
        *,
        already_accounted: bool = False,
        previous_tokens: int = 0,
    ) -> None:
        name = str(provider or "").strip()
        target = str(reservation_id or "").strip()
        if not name or not target:
            return
        window = self._windows.get(name)
        if window is None:
            return
        for index, sample in enumerate(window.samples):
            if sample.reservation_id != target:
                continue
            tokens = (
                max(0, sample.tokens - max(0, previous_tokens)
                    + max(0, int(actual_tokens)))
                if already_accounted
                else max(0, int(actual_tokens))
            )
            window.samples[index] = _ProviderSample(
                at=sample.at,
                tokens=tokens,
                reservation_id=sample.reservation_id,
            )
            return

    def remove(self, provider: str, reservation_id: str) -> None:
        name = str(provider or "").strip()
        target = str(reservation_id or "").strip()
        window = self._windows.get(name)
        if window is None or not target:
            return
        window.samples = deque(
            item for item in window.samples
            if item.reservation_id != target
        )

    def snapshot(
        self,
        provider: str,
    ) -> dict[str, object]:
        name = str(provider or "").strip()
        now = self._clock() if callable(self._clock) else 0.0
        window = self._windows.get(name)
        if window is None:
            return {
                "provider": name,
                "requests_in_window": 0,
                "tokens_in_window": 0,
            }
        self._prune(window.samples, now)
        return {
            "provider": name,
            "requests_in_window": len(window.samples),
            "tokens_in_window": sum(item.tokens for item in window.samples),
        }

    def _prune(self, samples: deque[_ProviderSample], now: float) -> None:
        cutoff = now - self.window_seconds
        while samples and samples[0].at < cutoff:
            samples.popleft()


@dataclass(frozen=True)
class _WindowSnapshot:
    active: int
    samples: tuple[_UsageSample, ...]
    reservations: dict[str, QuotaReservation]


__all__ = [
    "AdaptiveConcurrencyLimiter",
    "ProviderRateLimiter",
    "_GatewayWindow",
    "_UsageSample",
    "_WindowSnapshot",
]
