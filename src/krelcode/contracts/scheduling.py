"""Durable scheduled-agent trigger contracts."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from krelcode.contracts.runtime_task import TaskSubmission


class ScheduleTriggerType(str, Enum):
    SCHEDULED_AT = "scheduled_at"
    FIXED_RATE = "fixed_rate"
    CRON = "cron"


class FixedRateBasis(str, Enum):
    SCHEDULED_TIME = "scheduled_time"
    COMPLETION_TIME = "completion_time"


class CronDstPolicy(str, Enum):
    ONCE = "once"
    RUN_TWICE = "run_twice"
    SKIP_AMBIGUOUS = "skip_ambiguous"


class ScheduleOverlapPolicy(str, Enum):
    QUEUE = "queue"
    SKIP = "skip"
    COALESCE_LATEST = "coalesce_latest"


class ScheduleMisfirePolicy(str, Enum):
    SKIP = "skip"
    RUN_LATEST = "run_latest"
    RUN_ALL = "run_all"
    PROMPT = "prompt"


class ScheduleOccurrenceStatus(str, Enum):
    PENDING = "pending"
    CLAIMED = "claimed"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"
    REPLACED = "replaced"
    PROMPT_REQUIRED = "prompt_required"


class TriggerSource(str, Enum):
    SCHEDULE = "schedule"
    WEBHOOK = "webhook"
    MESSAGE_QUEUE = "message_queue"
    INTERNAL_EVENT = "internal_event"


@dataclass(frozen=True)
class TriggerEnvelope:
    trigger_id: str
    source: TriggerSource | str
    submission: TaskSubmission
    occurred_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not str(self.trigger_id or "").strip():
            raise ValueError("TriggerEnvelope.trigger_id 不能为空")
        if not isinstance(self.submission, TaskSubmission):
            raise TypeError(
                "TriggerEnvelope.submission 必须是 TaskSubmission")
        object.__setattr__(
            self, "trigger_id", str(self.trigger_id).strip())
        object.__setattr__(self, "source", TriggerSource(self.source))
        object.__setattr__(
            self, "occurred_at", max(0.0, float(self.occurred_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


class TriggerProducerPort(Protocol):
    async def poll_triggers(
        self,
        *,
        limit: int = 100,
    ) -> Sequence[TriggerEnvelope]: ...


@dataclass(frozen=True)
class ScheduleLease:
    scope_id: str
    lease_id: str
    owner_id: str
    execution_epoch: int
    fence_token: str
    acquired_at: float = field(default_factory=time.time)
    heartbeat_at: float = field(default_factory=time.time)
    expires_at: float = 0.0

    def __post_init__(self) -> None:
        for name in ("scope_id", "lease_id", "owner_id", "fence_token"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.scope_id or not self.fence_token:
            raise ValueError("ScheduleLease 缺少 scope/fence token")
        object.__setattr__(
            self, "execution_epoch", max(1, int(self.execution_epoch)))
        for name in ("acquired_at", "heartbeat_at", "expires_at"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))

    @property
    def active(self) -> bool:
        return self.expires_at <= 0 or time.time() < self.expires_at

    def to_dict(self) -> dict[str, object]:
        return {
            "scope_id": self.scope_id,
            "lease_id": self.lease_id,
            "owner_id": self.owner_id,
            "execution_epoch": self.execution_epoch,
            "fence_token": self.fence_token,
            "acquired_at": self.acquired_at,
            "heartbeat_at": self.heartbeat_at,
            "expires_at": self.expires_at,
            "active": self.active,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ScheduleLease":
        return cls(
            scope_id=str(raw.get("scope_id") or ""),
            lease_id=str(raw.get("lease_id") or ""),
            owner_id=str(raw.get("owner_id") or ""),
            execution_epoch=int(str(raw.get("execution_epoch") or 0)),
            fence_token=str(raw.get("fence_token") or ""),
            acquired_at=float(str(raw.get("acquired_at") or 0.0)),
            heartbeat_at=float(str(raw.get("heartbeat_at") or 0.0)),
            expires_at=float(str(raw.get("expires_at") or 0.0)),
        )


class ScheduleLeaseConflict(RuntimeError):
    """Another live scheduler owns the trigger scope."""


class ScheduleFenceConflict(RuntimeError):
    """A stale scheduler attempted to mutate a fenced occurrence."""


class ScheduleLeasePort(Protocol):
    def acquire_lease(
        self,
        *,
        scope_id: str,
        owner_id: str,
        lease_id: str,
        ttl_seconds: float,
        expected_execution_epoch: int = 0,
        now: float | None = None,
    ) -> ScheduleLease: ...

    def heartbeat_lease(
        self,
        *,
        scope_id: str,
        fence_token: str,
        ttl_seconds: float,
        now: float | None = None,
    ) -> ScheduleLease: ...

    def release_lease(
        self,
        *,
        scope_id: str,
        fence_token: str,
        now: float | None = None,
    ) -> bool: ...

@dataclass(frozen=True)
class CronHourMinuteExpression:
    """Initial safe subset: arbitrary minute/hour fields, wildcard calendar."""

    expression: str
    minutes: tuple[int, ...] = ()
    hours: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        raw = " ".join(str(self.expression or "").split())
        if not raw:
            raise ValueError("Cron expression 不能为空")
        fields = raw.split(" ")
        if len(fields) != 5:
            raise ValueError("Cron expression 必须包含 5 个字段")
        minute_field, hour_field, day, month, weekday = fields
        if any(item != "*" for item in (day, month, weekday)):
            raise ValueError(
                "当前 Cron 子集仅支持日期字段为 '*' 的固定小时/分钟规则")
        minutes = _cron_values(minute_field, 0, 59)
        hours = _cron_values(hour_field, 0, 23)
        object.__setattr__(self, "expression", raw)
        object.__setattr__(self, "minutes", minutes)
        object.__setattr__(self, "hours", hours)

    def matches(self, local_time: datetime) -> bool:
        return (
            local_time.minute in self.minutes
            and local_time.hour in self.hours
            and local_time.second == 0
        )

    @classmethod
    def parse(cls, expression: str) -> "CronHourMinuteExpression":
        return cls(expression=expression)


@dataclass(frozen=True)
class ScheduleDefinition:
    schedule_id: str
    name: str
    submission: TaskSubmission
    trigger_type: ScheduleTriggerType | str
    enabled: bool = True
    scheduled_at: float | None = None
    fixed_rate_seconds: float | None = None
    fixed_rate_basis: FixedRateBasis | str = (
        FixedRateBasis.SCHEDULED_TIME)
    cron_expression: str = ""
    timezone: str = "UTC"
    cron_dst_policy: CronDstPolicy | str = CronDstPolicy.ONCE
    start_at: float | None = None
    end_at: float | None = None
    max_concurrency: int = 1
    overlap_policy: ScheduleOverlapPolicy | str = (
        ScheduleOverlapPolicy.QUEUE)
    misfire_policy: ScheduleMisfirePolicy | str = (
        ScheduleMisfirePolicy.SKIP)
    misfire_grace_seconds: float = 60.0
    max_catch_up_runs: int = 100
    max_dispatches_per_cycle: int = 20
    max_triggers_per_minute: int = 60
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("schedule_id", "name", "timezone", "cron_expression"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.schedule_id or not self.name:
            raise ValueError("ScheduleDefinition 缺少 schedule_id/name")
        if not isinstance(self.submission, TaskSubmission):
            raise TypeError(
                "ScheduleDefinition.submission 必须是 TaskSubmission")
        object.__setattr__(
            self, "trigger_type", ScheduleTriggerType(self.trigger_type))
        object.__setattr__(self, "enabled", bool(self.enabled))
        trigger = ScheduleTriggerType(self.trigger_type)
        if trigger is ScheduleTriggerType.SCHEDULED_AT:
            if self.scheduled_at is None:
                raise ValueError("scheduled_at 触发必须提供 scheduled_at")
            object.__setattr__(
                self, "scheduled_at", float(self.scheduled_at))
        elif trigger is ScheduleTriggerType.FIXED_RATE:
            if (
                self.fixed_rate_seconds is None
                or float(self.fixed_rate_seconds) <= 0
            ):
                raise ValueError("fixed_rate_seconds 必须大于 0")
            if self.start_at is None:
                raise ValueError("FixedRate 必须提供 start_at")
            object.__setattr__(
                self, "fixed_rate_seconds", float(self.fixed_rate_seconds))
        else:
            try:
                ZoneInfo(self.timezone or "UTC")
            except ZoneInfoNotFoundError as exc:
                raise ValueError(
                    f"未知 IANA timezone: {self.timezone}") from exc
            CronHourMinuteExpression.parse(self.cron_expression)
            if self.start_at is None:
                raise ValueError("Cron 必须提供 start_at")
        object.__setattr__(
            self, "fixed_rate_basis", FixedRateBasis(self.fixed_rate_basis))
        object.__setattr__(
            self, "cron_dst_policy", CronDstPolicy(self.cron_dst_policy))
        object.__setattr__(
            self, "overlap_policy", ScheduleOverlapPolicy(
                self.overlap_policy))
        object.__setattr__(
            self, "misfire_policy", ScheduleMisfirePolicy(
                self.misfire_policy))
        object.__setattr__(
            self, "max_concurrency", max(1, int(self.max_concurrency)))
        object.__setattr__(
            self,
            "misfire_grace_seconds",
            max(0.0, float(self.misfire_grace_seconds)),
        )
        object.__setattr__(
            self, "max_catch_up_runs", max(1, int(self.max_catch_up_runs)))
        object.__setattr__(
            self,
            "max_dispatches_per_cycle",
            max(1, int(self.max_dispatches_per_cycle)),
        )
        object.__setattr__(
            self,
            "max_triggers_per_minute",
            max(1, int(self.max_triggers_per_minute)),
        )
        for name in ("start_at", "end_at"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, float(value))
        if (
            self.start_at is not None
            and self.end_at is not None
            and self.end_at < self.start_at
        ):
            raise ValueError("ScheduleDefinition.end_at 早于 start_at")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def in_window(self, at: float) -> bool:
        return (
            (self.start_at is None or at >= self.start_at)
            and (self.end_at is None or at < self.end_at)
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "schedule_id": self.schedule_id,
            "name": self.name,
            "submission": self.submission.to_dict(),
            "trigger_type": ScheduleTriggerType(self.trigger_type).value,
            "enabled": self.enabled,
            "scheduled_at": self.scheduled_at,
            "fixed_rate_seconds": self.fixed_rate_seconds,
            "fixed_rate_basis": FixedRateBasis(
                self.fixed_rate_basis).value,
            "cron_expression": self.cron_expression,
            "timezone": self.timezone,
            "cron_dst_policy": CronDstPolicy(self.cron_dst_policy).value,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "max_concurrency": self.max_concurrency,
            "overlap_policy": ScheduleOverlapPolicy(
                self.overlap_policy).value,
            "misfire_policy": ScheduleMisfirePolicy(
                self.misfire_policy).value,
            "misfire_grace_seconds": self.misfire_grace_seconds,
            "max_catch_up_runs": self.max_catch_up_runs,
            "max_dispatches_per_cycle": self.max_dispatches_per_cycle,
            "max_triggers_per_minute": self.max_triggers_per_minute,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ScheduleOccurrence:
    occurrence_id: str
    schedule_id: str
    scheduled_for_utc: float
    scheduled_local: str = ""
    timezone: str = "UTC"
    expression: str = ""
    status: ScheduleOccurrenceStatus | str = (
        ScheduleOccurrenceStatus.PENDING)
    claim_id: str = ""
    dispatcher_epoch: int = 0
    fence_token: str = ""
    claimed_at: float = 0.0
    dispatched_at: float = 0.0
    task_id: str = ""
    reason: str = ""
    replaced_by_id: str = ""
    completed_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "occurrence_id",
            "schedule_id",
            "scheduled_local",
            "timezone",
            "expression",
            "claim_id",
            "fence_token",
            "task_id",
            "reason",
            "replaced_by_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.schedule_id:
            raise ValueError("ScheduleOccurrence.schedule_id 不能为空")
        object.__setattr__(
            self, "scheduled_for_utc", float(self.scheduled_for_utc))
        derived_id = occurrence_id(
            self.schedule_id, self.scheduled_for_utc)
        if not self.occurrence_id:
            object.__setattr__(self, "occurrence_id", derived_id)
        elif self.occurrence_id != derived_id:
            raise ValueError("ScheduleOccurrence occurrence_id 不匹配")
        object.__setattr__(
            self, "status", ScheduleOccurrenceStatus(self.status))
        object.__setattr__(
            self, "dispatcher_epoch", max(0, int(self.dispatcher_epoch)))
        for name in (
            "claimed_at", "dispatched_at", "completed_at",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @classmethod
    def create(
        cls,
        *,
        schedule_id: str,
        scheduled_for_utc: float,
        scheduled_local: str = "",
        timezone: str = "UTC",
        expression: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> "ScheduleOccurrence":
        return cls(
            occurrence_id=occurrence_id(
                schedule_id, scheduled_for_utc),
            schedule_id=schedule_id,
            scheduled_for_utc=scheduled_for_utc,
            scheduled_local=scheduled_local,
            timezone=timezone,
            expression=expression,
            metadata=metadata or {},
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "occurrence_id": self.occurrence_id,
            "schedule_id": self.schedule_id,
            "scheduled_for_utc": self.scheduled_for_utc,
            "scheduled_local": self.scheduled_local,
            "timezone": self.timezone,
            "expression": self.expression,
            "status": ScheduleOccurrenceStatus(self.status).value,
            "claim_id": self.claim_id,
            "dispatcher_epoch": self.dispatcher_epoch,
            "fence_token": self.fence_token,
            "claimed_at": self.claimed_at,
            "dispatched_at": self.dispatched_at,
            "task_id": self.task_id,
            "reason": self.reason,
            "replaced_by_id": self.replaced_by_id,
            "completed_at": self.completed_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ScheduleOccurrence":
        metadata_raw = raw.get("metadata")
        status_raw = raw.get("status") or "pending"
        return cls(
            occurrence_id=str(raw.get("occurrence_id") or ""),
            schedule_id=str(raw.get("schedule_id") or ""),
            scheduled_for_utc=float(
                str(raw.get("scheduled_for_utc") or 0.0)),
            scheduled_local=str(raw.get("scheduled_local") or ""),
            timezone=str(raw.get("timezone") or "UTC"),
            expression=str(raw.get("expression") or ""),
            status=(
                status_raw.value
                if isinstance(status_raw, ScheduleOccurrenceStatus)
                else str(status_raw)
            ),
            claim_id=str(raw.get("claim_id") or ""),
            dispatcher_epoch=int(str(raw.get("dispatcher_epoch") or 0)),
            fence_token=str(raw.get("fence_token") or ""),
            claimed_at=float(str(raw.get("claimed_at") or 0.0)),
            dispatched_at=float(str(raw.get("dispatched_at") or 0.0)),
            task_id=str(raw.get("task_id") or ""),
            reason=str(raw.get("reason") or ""),
            replaced_by_id=str(raw.get("replaced_by_id") or ""),
            completed_at=float(str(raw.get("completed_at") or 0.0)),
            metadata=(
                dict(metadata_raw)
                if isinstance(metadata_raw, Mapping) else {}
            ),
        )


@dataclass(frozen=True)
class ScheduleMetrics:
    """Runtime scheduling metrics, not business Outcome metrics.

    ``runtime_completion_rate`` is derived from Runtime Task terminal states.
    A business acceptance ratio belongs in ``business_outcome_rate`` and is
    intentionally unavailable until schedule occurrences are linked to the
    authoritative Outcome ledger.
    """

    schedule_id: str
    occurrences: int = 0
    dispatched: int = 0
    completed: int = 0
    skipped: int = 0
    failed: int = 0
    missed: int = 0
    replaced: int = 0
    prompt_required: int = 0
    active_occurrences: int = 0
    claim_conflicts: int = 0
    trigger_latency_p50_ms: float = 0.0
    trigger_latency_p95_ms: float = 0.0
    next_due_at: float | None = None
    runtime_completion_rate: float = 0.0
    business_outcome_rate: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "occurrences", "dispatched", "completed", "skipped",
            "failed", "replaced", "prompt_required",
            "missed",
            "active_occurrences", "claim_conflicts",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in (
            "trigger_latency_p50_ms", "trigger_latency_p95_ms",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self,
            "runtime_completion_rate",
            min(1.0, max(0.0, float(self.runtime_completion_rate))),
        )
        if self.business_outcome_rate is not None:
            object.__setattr__(
                self,
                "business_outcome_rate",
                min(1.0, max(0.0, float(self.business_outcome_rate))),
            )
        if self.next_due_at is not None:
            object.__setattr__(
                self, "next_due_at", float(self.next_due_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "schedule_id": self.schedule_id,
            "occurrences": self.occurrences,
            "dispatched": self.dispatched,
            "completed": self.completed,
            "skipped": self.skipped,
            "failed": self.failed,
            "missed": self.missed,
            "replaced": self.replaced,
            "prompt_required": self.prompt_required,
            "active_occurrences": self.active_occurrences,
            "claim_conflicts": self.claim_conflicts,
            "trigger_latency_p50_ms": self.trigger_latency_p50_ms,
            "trigger_latency_p95_ms": self.trigger_latency_p95_ms,
            "next_due_at": self.next_due_at,
            "runtime_completion_rate": self.runtime_completion_rate,
            "business_outcome_rate": self.business_outcome_rate,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ScheduleCycleResult:
    schedule_id: str
    created_occurrences: int = 0
    claimed_occurrences: int = 0
    dispatched_occurrences: int = 0
    completed_occurrences: int = 0
    skipped_occurrences: int = 0
    failed_occurrences: int = 0
    replaced_occurrences: int = 0
    prompt_required_occurrences: int = 0
    next_due_at: float | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "schedule_id", str(self.schedule_id or "").strip())
        for name in (
            "created_occurrences",
            "claimed_occurrences",
            "dispatched_occurrences",
            "completed_occurrences",
            "skipped_occurrences",
            "failed_occurrences",
            "replaced_occurrences",
            "prompt_required_occurrences",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        if self.next_due_at is not None:
            object.__setattr__(
                self, "next_due_at", float(self.next_due_at))
        object.__setattr__(self, "reason", str(self.reason or ""))


class ScheduleStorePort(Protocol):
    def upsert_definition(
        self, definition: ScheduleDefinition,
    ) -> ScheduleDefinition: ...

    def get_definition(
        self, schedule_id: str,
    ) -> ScheduleDefinition | None: ...

    def list_definitions(self) -> tuple[ScheduleDefinition, ...]: ...

    def ensure_occurrence(
        self, occurrence: ScheduleOccurrence,
    ) -> ScheduleOccurrence: ...

    def get_occurrence(
        self, occurrence_id: str,
    ) -> ScheduleOccurrence | None: ...

    def claim(
        self,
        schedule_id: str,
        occurrence_id: str,
        *,
        claim_id: str,
        now: float | None = None,
        dispatcher_epoch: int = 0,
        fence_token: str = "",
        reclaim_unbound: bool = False,
    ) -> ScheduleOccurrence | None: ...

    def adopt_claim(
        self,
        occurrence_id: str,
        *,
        dispatcher_epoch: int,
        fence_token: str,
        expected_task_id: str = "",
    ) -> ScheduleOccurrence | None: ...

    def mark_dispatched(
        self,
        occurrence_id: str,
        *,
        task_id: str,
        dispatched_at: float | None = None,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence: ...

    def mark_completed(
        self,
        occurrence_id: str,
        *,
        completed_at: float | None = None,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence: ...

    def mark_skipped(
        self,
        occurrence_id: str,
        *,
        reason: str,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence: ...

    def mark_failed(
        self,
        occurrence_id: str,
        *,
        reason: str,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence: ...

    def mark_replaced(
        self,
        occurrence_id: str,
        *,
        replaced_by_id: str,
        reason: str = "coalesced into newer occurrence",
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence: ...

    def mark_prompt_required(
        self,
        occurrence_id: str,
        *,
        reason: str,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence: ...

    def list_occurrences(
        self, schedule_id: str = "",
    ) -> tuple[ScheduleOccurrence, ...]: ...

    def cursor(self, schedule_id: str) -> float: ...

    def set_cursor(
        self,
        schedule_id: str,
        cursor: float,
        *,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> None: ...

    def claim_conflicts(self, schedule_id: str) -> int: ...


def occurrence_id(schedule_id: str, scheduled_for_utc: float) -> str:
    return "occurrence-" + hashlib.sha256(
        f"{schedule_id}:{float(scheduled_for_utc):.9f}".encode("utf-8")
    ).hexdigest()[:24]


def schedule_occurrence_idempotency_key(
    occurrence: ScheduleOccurrence,
) -> str:
    """Return the Task-submission key for one scheduled occurrence.

    This deduplicates trigger fan-out into one Runtime Task. It does not make
    external writes, notifications or payments exactly-once; those operations
    still require the resource-side receipt, authoritative lookup or business
    idempotency mechanism owned by the executing tool.
    """

    return f"schedule:{occurrence.schedule_id}:{occurrence.occurrence_id}"


def _cron_values(field_value: str, minimum: int, maximum: int) -> tuple[int, ...]:
    values: set[int] = set()
    for part in field_value.split(","):
        part = part.strip()
        if not part:
            raise ValueError("Cron 字段不能包含空值")
        if part == "*":
            values.update(range(minimum, maximum + 1))
            continue
        if "-" in part:
            start_text, end_text = part.split("-", 1)
            start = int(start_text)
            end = int(end_text)
            if start > end:
                raise ValueError("Cron range 起始值大于结束值")
            values.update(range(start, end + 1))
            continue
        if not re.fullmatch(r"\d+", part):
            raise ValueError(f"不支持的 Cron 字段值: {part}")
        values.add(int(part))
    if any(item < minimum or item > maximum for item in values):
        raise ValueError("Cron 字段值超出范围")
    return tuple(sorted(values))


__all__ = [
    "CronDstPolicy",
    "CronHourMinuteExpression",
    "FixedRateBasis",
    "ScheduleDefinition",
    "ScheduleCycleResult",
    "ScheduleFenceConflict",
    "ScheduleLease",
    "ScheduleLeaseConflict",
    "ScheduleLeasePort",
    "ScheduleMetrics",
    "ScheduleMisfirePolicy",
    "ScheduleOccurrence",
    "ScheduleOccurrenceStatus",
    "ScheduleOverlapPolicy",
    "ScheduleStorePort",
    "ScheduleTriggerType",
    "TriggerEnvelope",
    "TriggerProducerPort",
    "TriggerSource",
    "occurrence_id",
    "schedule_occurrence_idempotency_key",
]
