"""Internal state models shared by quota admission and settlement."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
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
class _TenantWindow:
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
    "ProviderRateLimiter",
    "_TenantWindow",
    "_UsageSample",
    "_WindowSnapshot",
]
