"""Internal state models shared by quota admission and settlement."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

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
class _WindowSnapshot:
    active: int
    samples: tuple[_UsageSample, ...]
    reservations: dict[str, QuotaReservation]


__all__ = [
    "_TenantWindow",
    "_UsageSample",
    "_WindowSnapshot",
]
