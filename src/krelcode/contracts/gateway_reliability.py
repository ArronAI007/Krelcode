"""LLM call reliability, retry classification and recovery event contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from ..core.errors import (
    LLMErrorClassification,
    LLMErrorKind,
    LLMRecoveryAction,
    LLMRecoveryDecision,
)


class GatewayRecoveryEventKind(str, Enum):
    RETRY_SCHEDULED = "retry_scheduled"
    FALLBACK_SELECTED = "fallback_selected"
    HEALTH_REMOVED = "health_removed"
    TERMINAL_FAILURE = "terminal_failure"
    BUDGET_OVERAGE = "budget_overage"
    UNKNOWN_HOLD_RETAINED = "unknown_hold_retained"


MAX_RETRIES = 10
MAX_LLM_ATTEMPTS = MAX_RETRIES + 1


@dataclass(frozen=True)
class LLMCallBudget:
    """Identity and shared physical-attempt allowance for one logical call."""

    call_id: str
    deadline_at: float | None = None
    attempts_remaining: int = 1
    cost_remaining_usd: float | None = None
    retry_permitted: bool = True
    retry_tokens_remaining: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "call_id", str(self.call_id or "").strip())
        if not self.call_id:
            raise ValueError("LLMCallBudget.call_id 不能为空")
        if self.deadline_at is not None:
            object.__setattr__(self, "deadline_at", float(self.deadline_at))
        object.__setattr__(
            self, "attempts_remaining",
            min(MAX_LLM_ATTEMPTS, max(0, int(self.attempts_remaining))),
        )
        if self.cost_remaining_usd is not None:
            object.__setattr__(
                self,
                "cost_remaining_usd",
                max(0.0, float(self.cost_remaining_usd)),
            )
        object.__setattr__(
            self, "retry_permitted", bool(self.retry_permitted))
        if self.retry_tokens_remaining is not None:
            object.__setattr__(
                self,
                "retry_tokens_remaining",
                max(0, int(self.retry_tokens_remaining)),
            )

    def consume_attempt(self) -> "LLMCallBudget":
        if self.attempts_remaining <= 0:
            raise ValueError("LLMCallBudget 没有剩余 attempt")
        return LLMCallBudget(
            call_id=self.call_id,
            deadline_at=self.deadline_at,
            attempts_remaining=self.attempts_remaining - 1,
            cost_remaining_usd=self.cost_remaining_usd,
            retry_permitted=self.retry_permitted,
            retry_tokens_remaining=self.retry_tokens_remaining,
        )

    def consume_cost(self, amount_usd: float) -> "LLMCallBudget":
        if self.cost_remaining_usd is None:
            return self
        amount = max(0.0, float(amount_usd))
        if amount > self.cost_remaining_usd:
            raise ValueError("LLMCallBudget 成本额度不足")
        return LLMCallBudget(
            call_id=self.call_id,
            deadline_at=self.deadline_at,
            attempts_remaining=self.attempts_remaining,
            cost_remaining_usd=self.cost_remaining_usd - amount,
            retry_permitted=self.retry_permitted,
            retry_tokens_remaining=self.retry_tokens_remaining,
        )

    def consume_retry_tokens(self, tokens: int) -> "LLMCallBudget":
        amount = max(0, int(tokens))
        if self.retry_tokens_remaining is None:
            return self
        if amount > self.retry_tokens_remaining:
            raise ValueError("LLM retry token budget exhausted")
        return LLMCallBudget(
            call_id=self.call_id,
            deadline_at=self.deadline_at,
            attempts_remaining=self.attempts_remaining,
            cost_remaining_usd=self.cost_remaining_usd,
            retry_permitted=self.retry_permitted,
            retry_tokens_remaining=self.retry_tokens_remaining - amount,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "call_id": self.call_id,
            "deadline_at": self.deadline_at,
            "attempts_remaining": self.attempts_remaining,
            "cost_remaining_usd": self.cost_remaining_usd,
            "retry_permitted": self.retry_permitted,
            "retry_tokens_remaining": self.retry_tokens_remaining,
        }


@dataclass(frozen=True)
class GatewayRecoveryEvent:
    kind: GatewayRecoveryEventKind | str
    call_id: str
    attempt_id: str
    provider: str
    model: str
    occurred_at: float
    error_kind: LLMErrorKind | str | None = None
    action: LLMRecoveryAction | str | None = None
    committed: bool = False
    execution_uncertain: bool = False
    attempts_remaining: int = 0
    cost_remaining_usd: float | None = None
    deadline_at: float | None = None
    delay_seconds: float = 0.0
    reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", GatewayRecoveryEventKind(self.kind))
        for name in (
            "call_id", "attempt_id", "provider", "model", "reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if self.error_kind is not None:
            object.__setattr__(
                self, "error_kind", LLMErrorKind(self.error_kind))
        if self.action is not None:
            object.__setattr__(
                self, "action", LLMRecoveryAction(self.action))
        object.__setattr__(self, "occurred_at", max(
            0.0, float(self.occurred_at)))
        object.__setattr__(self, "committed", bool(self.committed))
        object.__setattr__(
            self, "execution_uncertain", bool(self.execution_uncertain))
        object.__setattr__(
            self, "attempts_remaining",
            max(0, int(self.attempts_remaining)),
        )
        if self.cost_remaining_usd is not None:
            object.__setattr__(
                self,
                "cost_remaining_usd",
                max(0.0, float(self.cost_remaining_usd)),
            )
        if self.deadline_at is not None:
            object.__setattr__(
                self, "deadline_at", float(self.deadline_at))
        object.__setattr__(
            self, "delay_seconds",
            max(0.0, float(self.delay_seconds)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": _enum_value(self.kind),
            "call_id": self.call_id,
            "attempt_id": self.attempt_id,
            "provider": self.provider,
            "model": self.model,
            "occurred_at": self.occurred_at,
            "error_kind": (
                _enum_value(self.error_kind)
                if self.error_kind is not None else None
            ),
            "action": (
                _enum_value(self.action)
                if self.action is not None else None
            ),
            "committed": self.committed,
            "execution_uncertain": self.execution_uncertain,
            "attempts_remaining": self.attempts_remaining,
            "cost_remaining_usd": self.cost_remaining_usd,
            "deadline_at": self.deadline_at,
            "delay_seconds": self.delay_seconds,
            "reason": self.reason,
        }


def _enum_value(value: object) -> str:
    return str(getattr(value, "value", value))


__all__ = [
    "GatewayRecoveryEvent",
    "GatewayRecoveryEventKind",
    "LLMCallBudget",
    "LLMErrorClassification",
    "LLMErrorKind",
    "LLMRecoveryAction",
    "LLMRecoveryDecision",
]
