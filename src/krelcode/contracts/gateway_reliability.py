"""LLM call reliability, retry classification and recovery event contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Tuple

from ..core.errors import (
    LLMErrorClassification,
    LLMErrorKind,
    LLMRecoveryAction,
    LLMRecoveryDecision,
)
from ..core.messages import Message


class GatewayRecoveryEventKind(str, Enum):
    RETRY_SCHEDULED = "retry_scheduled"
    FALLBACK_SELECTED = "fallback_selected"
    HEALTH_REMOVED = "health_removed"
    TERMINAL_FAILURE = "terminal_failure"
    BUDGET_OVERAGE = "budget_overage"
    UNKNOWN_HOLD_RETAINED = "unknown_hold_retained"


MAX_RETRIES = 10
MAX_LLM_ATTEMPTS = MAX_RETRIES + 1


class BatchJobStatus(str, Enum):
    """Provider-native offline batch lifecycle states."""

    SUBMITTED = "submitted"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class BatchItemStatus(str, Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


BATCH_TERMINAL_JOB_STATUSES = frozenset({
    BatchJobStatus.COMPLETED,
    BatchJobStatus.PARTIAL,
    BatchJobStatus.FAILED,
    BatchJobStatus.EXPIRED,
    BatchJobStatus.CANCELLED,
})


@dataclass(frozen=True)
class BatchRequestItem:
    """One independent offline prompt; never merged with a sibling prompt."""

    custom_id: str
    messages: Tuple[Message, ...]
    tools: Tuple[Mapping[str, object], ...] = ()
    max_tokens: int = 0
    task_id: str = ""
    deadline_at: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        custom_id = str(self.custom_id or "").strip()
        if not custom_id:
            raise ValueError("BatchRequestItem.custom_id 不能为空")
        messages = tuple(self.messages)
        if not messages:
            raise ValueError("BatchRequestItem.messages 不能为空")
        object.__setattr__(self, "custom_id", custom_id)
        object.__setattr__(self, "messages", messages)
        object.__setattr__(
            self,
            "tools",
            tuple(MappingProxyType(dict(item)) for item in self.tools),
        )
        object.__setattr__(self, "max_tokens", max(0, int(self.max_tokens)))
        object.__setattr__(self, "task_id", str(self.task_id or "").strip())
        if self.deadline_at is not None:
            object.__setattr__(self, "deadline_at", float(self.deadline_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def is_background(self) -> bool:
        """Whether this item is explicitly deferred/background eligible.

        Foreground/interactive requests must not wait for a provider-native
        batch window.  Callers must opt in via scheduling_class=background,
        priority=low, or an explicit background/deferred/batch_eligible flag.
        """
        metadata = self.metadata
        scheduling = str(
            metadata.get("scheduling_class") or "").strip().lower()
        priority = str(metadata.get("priority") or "").strip().lower()
        if scheduling in ("interactive", "normal"):
            return False
        if priority in ("urgent", "high"):
            return False
        return bool(
            scheduling == "background"
            or priority == "low"
            or metadata.get("background") is True
            or metadata.get("deferred") is True
            or metadata.get("batch_eligible") is True
        )


@dataclass(frozen=True)
class BatchItemOutcome:
    """Per-item result with independent accounting and failure state."""

    custom_id: str
    status: BatchItemStatus | str
    content: str = ""
    usage: Mapping[str, int] = field(default_factory=dict)
    error: str = ""
    finish_reason: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "custom_id", str(self.custom_id or "").strip())
        object.__setattr__(self, "status", BatchItemStatus(self.status))
        object.__setattr__(self, "content", str(self.content or ""))
        object.__setattr__(self, "error", str(self.error or ""))
        object.__setattr__(
            self, "finish_reason", str(self.finish_reason or ""))
        object.__setattr__(
            self,
            "usage",
            MappingProxyType({
                str(key): max(0, int(value))
                for key, value in dict(self.usage).items()
            }),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "custom_id": self.custom_id,
            "status": _enum_value(self.status),
            "content": self.content,
            "usage": dict(self.usage),
            "error": self.error,
            "finish_reason": self.finish_reason,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "BatchItemOutcome":
        usage = data.get("usage")
        metadata = data.get("metadata")
        return cls(
            custom_id=str(data.get("custom_id") or ""),
            status=str(data.get("status") or BatchItemStatus.FAILED.value),
            content=str(data.get("content") or ""),
            usage=usage if isinstance(usage, Mapping) else {},
            error=str(data.get("error") or ""),
            finish_reason=str(data.get("finish_reason") or ""),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class BatchJobHandle:
    """Opaque provider-side batch job handle."""

    job_id: str
    provider: str
    status: BatchJobStatus | str
    item_ids: Tuple[str, ...] = ()
    model: str = ""
    submitted_at: float = 0.0
    completed_at: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        job_id = str(self.job_id or "").strip()
        if not job_id:
            raise ValueError("BatchJobHandle.job_id 不能为空")
        object.__setattr__(self, "job_id", job_id)
        object.__setattr__(
            self, "provider", str(self.provider or "").strip())
        object.__setattr__(self, "status", BatchJobStatus(self.status))
        object.__setattr__(
            self, "item_ids",
            tuple(str(item) for item in self.item_ids if str(item)))
        object.__setattr__(self, "model", str(self.model or "").strip())
        object.__setattr__(
            self, "submitted_at", max(0.0, float(self.submitted_at)))
        if self.completed_at is not None:
            object.__setattr__(
                self, "completed_at", max(0.0, float(self.completed_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class BatchJobState:
    """Durable local view of one provider-native offline batch job."""

    job_id: str
    provider: str
    status: BatchJobStatus | str
    items: Tuple[BatchItemOutcome, ...] = ()
    submitted_at: float = 0.0
    completed_at: float | None = None
    error: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "job_id", str(self.job_id or "").strip())
        if not self.job_id:
            raise ValueError("BatchJobState.job_id 不能为空")
        object.__setattr__(
            self, "provider", str(self.provider or "").strip())
        object.__setattr__(self, "status", BatchJobStatus(self.status))
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(
            self, "submitted_at", max(0.0, float(self.submitted_at)))
        if self.completed_at is not None:
            object.__setattr__(
                self, "completed_at", max(0.0, float(self.completed_at)))
        object.__setattr__(self, "error", str(self.error or ""))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def terminal(self) -> bool:
        return self.status in BATCH_TERMINAL_JOB_STATUSES

    @property
    def succeeded_count(self) -> int:
        return sum(
            1 for item in self.items
            if item.status is BatchItemStatus.SUCCEEDED)

    @property
    def failed_count(self) -> int:
        return sum(
            1 for item in self.items
            if item.status is not BatchItemStatus.SUCCEEDED)

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "provider": self.provider,
            "status": _enum_value(self.status),
            "items": [item.to_dict() for item in self.items],
            "submitted_at": self.submitted_at,
            "completed_at": self.completed_at,
            "error": self.error,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "BatchJobState":
        raw_items = data.get("items")
        items = tuple(
            BatchItemOutcome.from_dict(item)
            for item in raw_items
            if isinstance(item, Mapping)
        ) if isinstance(raw_items, (list, tuple)) else ()
        metadata = data.get("metadata")
        completed = data.get("completed_at")
        return cls(
            job_id=str(data.get("job_id") or ""),
            provider=str(data.get("provider") or ""),
            status=str(data.get("status") or BatchJobStatus.FAILED.value),
            items=items,
            submitted_at=float(str(data.get("submitted_at") or 0.0)),
            completed_at=(
                float(str(completed)) if completed is not None else None),
            error=str(data.get("error") or ""),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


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
    "BATCH_TERMINAL_JOB_STATUSES",
    "BatchItemOutcome",
    "BatchItemStatus",
    "BatchJobHandle",
    "BatchJobState",
    "BatchJobStatus",
    "BatchRequestItem",
    "GatewayRecoveryEvent",
    "GatewayRecoveryEventKind",
    "LLMCallBudget",
    "LLMErrorClassification",
    "LLMErrorKind",
    "LLMRecoveryAction",
    "LLMRecoveryDecision",
]
