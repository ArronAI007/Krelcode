"""Durable ScheduledAt, FixedRate and initial Cron scheduler."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Mapping, Protocol, TypedDict
from uuid import uuid4
from zoneinfo import ZoneInfo

from ...contracts.runtime import (
    RuntimeTaskExecutorPort,
    RuntimeTaskHandle,
    RuntimeTaskState,
    RuntimeTaskStatus,
    TaskSubmission,
)
from ...contracts.scheduling import (
    CronDstPolicy,
    CronHourMinuteExpression,
    FixedRateBasis,
    ScheduleCycleResult,
    ScheduleDefinition,
    ScheduleFenceConflict,
    ScheduleLease,
    ScheduleLeaseConflict,
    ScheduleLeasePort,
    ScheduleMetrics,
    ScheduleMisfirePolicy,
    ScheduleOccurrence,
    ScheduleOccurrenceStatus,
    ScheduleOverlapPolicy,
    ScheduleStorePort,
    ScheduleTriggerType,
    schedule_occurrence_idempotency_key,
)


class ScheduleRuntimePort(Protocol):
    def submit_submission(
        self,
        submission: TaskSubmission,
        executor: RuntimeTaskExecutorPort,
    ) -> RuntimeTaskHandle: ...

    def inspect(self, task_id: str) -> RuntimeTaskState: ...


class _FenceKwargs(TypedDict):
    expected_fence_token: str
    dispatcher_epoch: int


class LocalScheduleScheduler:
    """Materialize due occurrences, claim them and submit one Task each."""

    def __init__(
        self,
        runtime: ScheduleRuntimePort,
        store: ScheduleStorePort,
        executors: Mapping[str, RuntimeTaskExecutorPort],
        *,
        owner_id: str = "local-scheduler",
        lease_store: ScheduleLeasePort | None = None,
        lease_scope_id: str = "schedule-dispatcher",
        lease_ttl_seconds: float = 60.0,
    ) -> None:
        self.runtime = runtime
        self.store = store
        self.executors = dict(executors)
        self.owner_id = str(owner_id or "local-scheduler").strip()
        self.lease_store = lease_store
        self.lease_scope_id = str(
            lease_scope_id or "schedule-dispatcher").strip()
        self.lease_ttl_seconds = float(lease_ttl_seconds)
        if self.lease_ttl_seconds <= 0:
            raise ValueError("lease_ttl_seconds 必须大于 0")

    async def run_once(
        self,
        *,
        now: float | None = None,
    ) -> tuple[ScheduleCycleResult, ...]:
        current = time.time() if now is None else float(now)
        lease = await self.acquire_scope_lease()
        if lease is None:
            unfenced_results = [
                await self._run_schedule(definition, current, None)
                for definition in self.store.list_definitions()
            ]
            return tuple(unfenced_results)
        try:
            lease = await self.heartbeat_scope_lease(lease)
            fenced_results: list[ScheduleCycleResult] = []
            for definition in self.store.list_definitions():
                lease = await self.heartbeat_scope_lease(lease)
                fenced_results.append(await self._run_schedule(
                    definition, current, lease))
        except BaseException:
            try:
                await self.release_scope_lease(lease)
            except (ScheduleLeaseConflict, ScheduleFenceConflict):
                pass
            raise
        else:
            await self.release_scope_lease(lease)
            return tuple(fenced_results)

    async def acquire_scope_lease(
        self,
        *,
        now: float | None = None,
    ) -> ScheduleLease | None:
        if self.lease_store is None:
            return None
        return self.lease_store.acquire_lease(
            scope_id=self.lease_scope_id,
            owner_id=self.owner_id,
            lease_id=f"{self.owner_id}:{time.time_ns()}:{uuid4().hex[:12]}",
            ttl_seconds=self.lease_ttl_seconds,
            now=now,
        )

    async def heartbeat_scope_lease(
        self,
        lease: ScheduleLease,
        *,
        now: float | None = None,
    ) -> ScheduleLease:
        if self.lease_store is None:
            return lease
        return self.lease_store.heartbeat_lease(
            scope_id=lease.scope_id,
            fence_token=lease.fence_token,
            ttl_seconds=self.lease_ttl_seconds,
            now=now,
        )

    async def release_scope_lease(
        self,
        lease: ScheduleLease,
        *,
        now: float | None = None,
    ) -> bool:
        if self.lease_store is None:
            return True
        return self.lease_store.release_lease(
            scope_id=lease.scope_id,
            fence_token=lease.fence_token,
            now=now,
        )

    async def run(
        self,
        stop_event: asyncio.Event,
        *,
        interval_seconds: float = 5.0,
    ) -> None:
        while not stop_event.is_set():
            try:
                await self.run_once()
            except ScheduleLeaseConflict:
                # A standby scheduler keeps polling for the next epoch.
                pass
            try:
                await asyncio.wait_for(
                    stop_event.wait(),
                    timeout=max(0.1, float(interval_seconds)),
                )
            except asyncio.TimeoutError:
                continue

    def metrics(
        self,
        schedule_id: str,
        *,
        now: float | None = None,
    ) -> ScheduleMetrics:
        current = time.time() if now is None else float(now)
        definition = self.store.get_definition(schedule_id)
        occurrences = self.store.list_occurrences(schedule_id)
        dispatched_latencies = [
            max(0.0, item.dispatched_at - item.scheduled_for_utc) * 1000.0
            for item in occurrences
            if item.dispatched_at > 0
        ]
        completed = sum(
            ScheduleOccurrenceStatus(item.status)
            is ScheduleOccurrenceStatus.COMPLETED
            for item in occurrences
        )
        failed = sum(
            ScheduleOccurrenceStatus(item.status)
            is ScheduleOccurrenceStatus.FAILED
            for item in occurrences
        )
        active = sum(
            ScheduleOccurrenceStatus(item.status)
            is ScheduleOccurrenceStatus.DISPATCHED
            or (
                ScheduleOccurrenceStatus(item.status)
                is ScheduleOccurrenceStatus.CLAIMED
                and bool(item.task_id)
            )
            for item in occurrences
        )
        terminal = completed + failed
        return ScheduleMetrics(
            schedule_id=schedule_id,
            occurrences=len(occurrences),
            dispatched=sum(
                item.dispatched_at > 0 for item in occurrences),
            completed=completed,
            skipped=sum(
                ScheduleOccurrenceStatus(item.status)
                is ScheduleOccurrenceStatus.SKIPPED
                for item in occurrences
            ),
            failed=failed,
            missed=sum(
                ScheduleOccurrenceStatus(item.status)
                is ScheduleOccurrenceStatus.SKIPPED
                and (
                    "missed" in item.reason
                    or item.reason in {
                        "superseded by run_latest",
                        "run_all catch-up limit exceeded",
                    }
                )
                for item in occurrences
            ),
            replaced=sum(
                ScheduleOccurrenceStatus(item.status)
                is ScheduleOccurrenceStatus.REPLACED
                for item in occurrences
            ),
            prompt_required=sum(
                ScheduleOccurrenceStatus(item.status)
                is ScheduleOccurrenceStatus.PROMPT_REQUIRED
                for item in occurrences
            ),
            active_occurrences=active,
            claim_conflicts=self.store.claim_conflicts(schedule_id),
            trigger_latency_p50_ms=_percentile(
                dispatched_latencies, 0.50),
            trigger_latency_p95_ms=_percentile(
                dispatched_latencies, 0.95),
            next_due_at=(
                self._next_due_at(definition, current)
                if definition is not None else None
            ),
            runtime_completion_rate=(
                completed / terminal if terminal else 0.0),
            business_outcome_rate=None,
            metadata={
                "completion_basis": "runtime_task_status",
                "business_outcome_available": False,
            },
        )

    async def _run_schedule(
        self,
        definition: ScheduleDefinition,
        now: float,
        lease: ScheduleLease | None,
    ) -> ScheduleCycleResult:
        completed = self._reconcile_dispatched(definition, now, lease)
        if not definition.enabled:
            return ScheduleCycleResult(
                definition.schedule_id,
                completed_occurrences=completed,
                next_due_at=None,
                reason="schedule disabled",
            )
        planned = self._materialize_due(definition, now)
        created = 0
        for occurrence in planned:
            existing = self.store.get_occurrence(occurrence.occurrence_id)
            if existing is None:
                self.store.ensure_occurrence(occurrence)
                created += 1
        if planned:
            self.store.set_cursor(
                definition.schedule_id,
                max(item.scheduled_for_utc for item in planned),
                **self._fence_kwargs(lease),
            )
        elif ScheduleTriggerType(definition.trigger_type) is (
            ScheduleTriggerType.CRON
        ):
            self.store.set_cursor(
                definition.schedule_id,
                now,
                **self._fence_kwargs(lease),
            )
        pending = [
            item for item in self.store.list_occurrences(
                definition.schedule_id)
            if ScheduleOccurrenceStatus(item.status)
            in {
                ScheduleOccurrenceStatus.PENDING,
                ScheduleOccurrenceStatus.CLAIMED,
            }
            and item.scheduled_for_utc <= now
        ]
        skipped, prompt, candidates = self._apply_misfire_policy(
            definition, pending, now, lease)
        replaced = 0
        active = self._active_occurrences(definition.schedule_id)
        if len(active) >= definition.max_concurrency and candidates:
            candidates, replaced = self._apply_overlap_policy(
                definition, candidates, active, lease)
        claimed = 0
        dispatched = 0
        failed = 0
        dispatch_limit = min(
            definition.max_dispatches_per_cycle,
            max(
                0,
                definition.max_triggers_per_minute
                - self._dispatches_in_last_minute(
                    definition.schedule_id, now),
            ),
        )
        for occurrence in candidates:
            if dispatched >= dispatch_limit:
                break
            if self._active_occurrence_count(definition.schedule_id) >= (
                definition.max_concurrency
            ):
                break
            claimed_occurrence = self._claim_for_dispatch(
                definition,
                occurrence,
                now=now,
                lease=lease,
            )
            if claimed_occurrence is None:
                continue
            claimed += 1
            executor = self.executors.get(definition.schedule_id)
            if executor is None:
                self.store.mark_failed(
                    claimed_occurrence.occurrence_id,
                    reason="schedule executor is missing",
                    **self._fence_kwargs(lease),
                )
                failed += 1
                continue
            submission = self._occurrence_submission(
                definition, claimed_occurrence)
            try:
                handle = self.runtime.submit_submission(submission, executor)
            except Exception as exc:
                self.store.mark_failed(
                    claimed_occurrence.occurrence_id,
                    reason=f"{type(exc).__name__}: {exc}",
                    **self._fence_kwargs(lease),
                )
                failed += 1
                continue
            if (
                claimed_occurrence.task_id
                and claimed_occurrence.task_id != str(handle.task_id)
            ):
                raise ScheduleFenceConflict(
                    "调度幂等键返回了不同的 Task，拒绝绑定 occurrence")
            self.store.mark_dispatched(
                claimed_occurrence.occurrence_id,
                task_id=str(handle.task_id),
                dispatched_at=now,
                **self._fence_kwargs(lease),
            )
            dispatched += 1
        return ScheduleCycleResult(
            definition.schedule_id,
            created_occurrences=created,
            claimed_occurrences=claimed,
            dispatched_occurrences=dispatched,
            completed_occurrences=completed,
            skipped_occurrences=skipped,
            failed_occurrences=failed,
            replaced_occurrences=replaced,
            prompt_required_occurrences=prompt,
            next_due_at=self._next_due_at(definition, now),
        )

    def _reconcile_dispatched(
        self,
        definition: ScheduleDefinition,
        now: float,
        lease: ScheduleLease | None,
    ) -> int:
        completed = 0
        for occurrence in self.store.list_occurrences(definition.schedule_id):
            if (
                ScheduleOccurrenceStatus(occurrence.status)
                is not ScheduleOccurrenceStatus.DISPATCHED
                or not occurrence.task_id
            ):
                continue
            try:
                state = self.runtime.inspect(occurrence.task_id)
            except (KeyError, RuntimeError):
                continue
            if not state.status.terminal:
                continue
            if state.status is RuntimeTaskStatus.INTERRUPTED:
                # Runtime rebuild owns recovery; do not turn a recoverable
                # scheduled task into a failed occurrence prematurely.
                continue
            if (
                lease is not None
                and occurrence.fence_token != lease.fence_token
            ):
                adopted = self.store.adopt_claim(
                    occurrence.occurrence_id,
                    dispatcher_epoch=lease.execution_epoch,
                    fence_token=lease.fence_token,
                    expected_task_id=occurrence.task_id,
                )
                if adopted is None:
                    continue
            if state.status is RuntimeTaskStatus.COMPLETED:
                self.store.mark_completed(
                    occurrence.occurrence_id,
                    completed_at=state.updated_at or now,
                    **self._fence_kwargs(lease),
                )
                completed += 1
            else:
                self.store.mark_failed(
                    occurrence.occurrence_id,
                    reason=f"task ended as {state.status.value}",
                    **self._fence_kwargs(lease),
                )
        return completed

    def _materialize_due(
        self,
        definition: ScheduleDefinition,
        now: float,
    ) -> tuple[ScheduleOccurrence, ...]:
        trigger = ScheduleTriggerType(definition.trigger_type)
        if trigger is ScheduleTriggerType.SCHEDULED_AT:
            scheduled = float(definition.scheduled_at or 0.0)
            if scheduled > now or not definition.in_window(scheduled):
                return ()
            return (ScheduleOccurrence.create(
                schedule_id=definition.schedule_id,
                scheduled_for_utc=scheduled,
                scheduled_local=_local_time(
                    scheduled, definition.timezone).isoformat(),
                timezone=definition.timezone,
            ),)
        if trigger is ScheduleTriggerType.FIXED_RATE:
            return self._fixed_rate_due(definition, now)
        return self._cron_due(definition, now)

    def _fixed_rate_due(
        self,
        definition: ScheduleDefinition,
        now: float,
    ) -> tuple[ScheduleOccurrence, ...]:
        interval = float(definition.fixed_rate_seconds or 0.0)
        anchor = float(definition.start_at or now)
        basis = FixedRateBasis(definition.fixed_rate_basis)
        cursor = self.store.cursor(definition.schedule_id)
        if basis is FixedRateBasis.COMPLETION_TIME:
            completed = [
                item for item in self.store.list_occurrences(
                    definition.schedule_id)
                if ScheduleOccurrenceStatus(item.status)
                is ScheduleOccurrenceStatus.COMPLETED
            ]
            last_completed = max(
                (item.completed_at for item in completed
                 if item.completed_at),
                default=0.0,
            )
            next_at = (
                last_completed + interval
                if last_completed > 0
                else max(anchor, cursor + interval if cursor else anchor)
            )
        else:
            first = max(anchor, cursor + interval if cursor else anchor)
            due_count = (
                int((now - first) // interval) + 1
                if first <= now else 0
            )
            first_index = max(0, due_count - definition.max_catch_up_runs)
            next_at = first + first_index * interval
        due: list[ScheduleOccurrence] = []
        single_completion_run = (
            basis is FixedRateBasis.COMPLETION_TIME)
        while (
            next_at <= now
            and definition.in_window(next_at)
            and len(due) < definition.max_catch_up_runs
        ):
            due.append(ScheduleOccurrence.create(
                schedule_id=definition.schedule_id,
                scheduled_for_utc=next_at,
                scheduled_local=_local_time(
                    next_at, definition.timezone).isoformat(),
                timezone=definition.timezone,
            ))
            if single_completion_run:
                break
            next_at += interval
        return tuple(due)

    def _cron_due(
        self,
        definition: ScheduleDefinition,
        now: float,
    ) -> tuple[ScheduleOccurrence, ...]:
        expression = CronHourMinuteExpression.parse(
            definition.cron_expression)
        zone = ZoneInfo(definition.timezone or "UTC")
        anchor = max(
            float(definition.start_at or now),
            self.store.cursor(definition.schedule_id),
        )
        local_anchor = datetime.fromtimestamp(anchor, zone)
        local_now = datetime.fromtimestamp(now, zone)
        due: list[ScheduleOccurrence] = []
        day = local_now.date()
        first_day = local_anchor.date()
        cursor = self.store.cursor(definition.schedule_id)
        while day >= first_day and len(due) < definition.max_catch_up_runs:
            for hour in expression.hours:
                for minute in expression.minutes:
                    candidates = _local_cron_instants(
                        day.year, day.month, day.day,
                        hour, minute, zone,
                        CronDstPolicy(definition.cron_dst_policy),
                    )
                    for local_time, timestamp, metadata in candidates:
                        if (
                            (
                                timestamp <= cursor
                                if cursor else timestamp < anchor
                            )
                            or timestamp > now
                            or not definition.in_window(timestamp)
                        ):
                            continue
                        due.append(ScheduleOccurrence.create(
                            schedule_id=definition.schedule_id,
                            scheduled_for_utc=timestamp,
                            scheduled_local=local_time.isoformat(),
                            timezone=definition.timezone,
                            expression=expression.expression,
                            metadata=metadata,
                        ))
                        if len(due) >= definition.max_catch_up_runs:
                            break
                    if len(due) >= definition.max_catch_up_runs:
                        break
                if len(due) >= definition.max_catch_up_runs:
                    break
            day -= timedelta(days=1)
        return tuple(sorted(
            due, key=lambda item: item.scheduled_for_utc))

    def _apply_misfire_policy(
        self,
        definition: ScheduleDefinition,
        pending: list[ScheduleOccurrence],
        now: float,
        lease: ScheduleLease | None,
    ) -> tuple[int, int, list[ScheduleOccurrence]]:
        policy = ScheduleMisfirePolicy(definition.misfire_policy)
        missed = [
            item for item in pending
            if item.scheduled_for_utc
            < now - definition.misfire_grace_seconds
            and item.metadata.get("misfire_prompt_resolved") is not True
        ]
        on_time = [item for item in pending if item not in missed]
        skipped = 0
        prompt = 0
        candidates = list(on_time)
        if not missed:
            return skipped, prompt, candidates
        if policy is ScheduleMisfirePolicy.SKIP:
            for item in missed:
                self.store.mark_skipped(
                    item.occurrence_id,
                    reason="missed",
                    **self._fence_kwargs(lease),
                )
                skipped += 1
        elif policy is ScheduleMisfirePolicy.PROMPT:
            for item in missed:
                self.store.mark_prompt_required(
                    item.occurrence_id,
                    reason="misfire requires prompt",
                    **self._fence_kwargs(lease),
                )
                prompt += 1
        elif policy is ScheduleMisfirePolicy.RUN_LATEST:
            for item in missed[:-1]:
                self.store.mark_skipped(
                    item.occurrence_id,
                    reason="superseded by run_latest",
                    **self._fence_kwargs(lease),
                )
                skipped += 1
            candidates.append(missed[-1])
        else:
            selected = missed[-definition.max_catch_up_runs:]
            for item in missed[:-definition.max_catch_up_runs]:
                self.store.mark_skipped(
                    item.occurrence_id,
                    reason="run_all catch-up limit exceeded",
                    **self._fence_kwargs(lease),
                )
                skipped += 1
            candidates.extend(selected)
        return skipped, prompt, sorted(
            candidates, key=lambda item: item.scheduled_for_utc)

    def _apply_overlap_policy(
        self,
        definition: ScheduleDefinition,
        candidates: list[ScheduleOccurrence],
        active: list[ScheduleOccurrence],
        lease: ScheduleLease | None,
    ) -> tuple[list[ScheduleOccurrence], int]:
        del active
        policy = ScheduleOverlapPolicy(definition.overlap_policy)
        if policy is ScheduleOverlapPolicy.QUEUE:
            return [], 0
        if policy is ScheduleOverlapPolicy.SKIP:
            for item in candidates:
                self.store.mark_skipped(
                    item.occurrence_id,
                    reason="schedule concurrency limit reached",
                    **self._fence_kwargs(lease),
                )
            return [], 0
        latest = candidates[-1]
        replaced = 0
        for item in candidates[:-1]:
            self.store.mark_replaced(
                item.occurrence_id,
                replaced_by_id=latest.occurrence_id,
                **self._fence_kwargs(lease),
            )
            replaced += 1
        return [], replaced

    def _active_occurrences(
        self,
        schedule_id: str,
    ) -> list[ScheduleOccurrence]:
        return [
            item for item in self.store.list_occurrences(schedule_id)
            if (
                ScheduleOccurrenceStatus(item.status)
                is ScheduleOccurrenceStatus.DISPATCHED
                or (
                    ScheduleOccurrenceStatus(item.status)
                    is ScheduleOccurrenceStatus.CLAIMED
                    and bool(item.task_id)
                )
            )
        ]

    def _active_occurrence_count(self, schedule_id: str) -> int:
        return len(self._active_occurrences(schedule_id))

    def _dispatches_in_last_minute(
        self,
        schedule_id: str,
        now: float,
    ) -> int:
        return sum(
            1 for item in self.store.list_occurrences(schedule_id)
            if item.dispatched_at > 0
            and item.dispatched_at >= now - 60.0
        )

    def _claim_for_dispatch(
        self,
        definition: ScheduleDefinition,
        occurrence: ScheduleOccurrence,
        *,
        now: float,
        lease: ScheduleLease | None,
    ) -> ScheduleOccurrence | None:
        status = ScheduleOccurrenceStatus(occurrence.status)
        if lease is None:
            if status is ScheduleOccurrenceStatus.CLAIMED:
                return occurrence
            return self.store.claim(
                definition.schedule_id,
                occurrence.occurrence_id,
                claim_id=self._claim_id(occurrence),
                now=now,
            )
        if status is ScheduleOccurrenceStatus.PENDING:
            return self.store.claim(
                definition.schedule_id,
                occurrence.occurrence_id,
                claim_id=self._claim_id(occurrence),
                now=now,
                dispatcher_epoch=lease.execution_epoch,
                fence_token=lease.fence_token,
            )
        if status is not ScheduleOccurrenceStatus.CLAIMED:
            return None
        if not occurrence.task_id:
            return self.store.claim(
                definition.schedule_id,
                occurrence.occurrence_id,
                claim_id=self._claim_id(occurrence),
                now=now,
                dispatcher_epoch=lease.execution_epoch,
                fence_token=lease.fence_token,
                reclaim_unbound=True,
            )
        return self.store.adopt_claim(
            occurrence.occurrence_id,
            dispatcher_epoch=lease.execution_epoch,
            fence_token=lease.fence_token,
            expected_task_id=occurrence.task_id,
        )

    def _fence_kwargs(self, lease: ScheduleLease | None) -> _FenceKwargs:
        return {
            "expected_fence_token": (
                lease.fence_token if lease is not None else ""),
            "dispatcher_epoch": (
                lease.execution_epoch if lease is not None else 0),
        }

    def _claim_id(self, occurrence: ScheduleOccurrence) -> str:
        return (
            f"{self.owner_id}:{occurrence.occurrence_id}:"
            f"{time.time_ns()}")

    def _occurrence_submission(
        self,
        definition: ScheduleDefinition,
        occurrence: ScheduleOccurrence,
    ) -> TaskSubmission:
        template = definition.submission
        business_base = (
            template.task.business_task_id
            or template.task.task_id
            or definition.schedule_id
        )
        task = replace(
            template.task,
            task_id="",
            runtime_execution_id="",
            business_task_id=(
                f"{business_base}:{occurrence.occurrence_id}"),
            parent_task_id="",
            root_task_id="",
            not_before=occurrence.scheduled_for_utc,
            idempotency_key=schedule_occurrence_idempotency_key(occurrence),
            resume_on_restart=True,
            metadata={
                **dict(template.task.metadata),
                "scheduled_occurrence_id": occurrence.occurrence_id,
                "schedule_id": occurrence.schedule_id,
                "scheduled_for_utc": occurrence.scheduled_for_utc,
                "template_idempotency_key": template.task.idempotency_key,
                "trigger_idempotency_scope": "task_submission_only",
                "side_effect_deduplication": "resource_receipt_required",
            },
        )
        return replace(
            template,
            task=task,
            not_before=occurrence.scheduled_for_utc,
            resume_on_restart=True,
        )

    def _next_due_at(
        self,
        definition: ScheduleDefinition | None,
        now: float,
    ) -> float | None:
        if definition is None or not definition.enabled:
            return None
        trigger = ScheduleTriggerType(definition.trigger_type)
        if trigger is ScheduleTriggerType.SCHEDULED_AT:
            scheduled = float(definition.scheduled_at or 0.0)
            existing = self.store.get_occurrence(
                ScheduleOccurrence.create(
                    schedule_id=definition.schedule_id,
                    scheduled_for_utc=scheduled,
                ).occurrence_id)
            return scheduled if existing is None and scheduled >= now else None
        if trigger is ScheduleTriggerType.FIXED_RATE:
            interval = float(definition.fixed_rate_seconds or 0.0)
            cursor = self.store.cursor(definition.schedule_id)
            anchor = float(definition.start_at or now)
            if FixedRateBasis(definition.fixed_rate_basis) is (
                FixedRateBasis.COMPLETION_TIME
            ):
                completed = [
                    item.completed_at
                    for item in self.store.list_occurrences(
                        definition.schedule_id)
                    if ScheduleOccurrenceStatus(item.status)
                    is ScheduleOccurrenceStatus.COMPLETED
                    and item.completed_at
                ]
                anchor = max([anchor] + completed)
                return (
                    anchor + interval
                    if completed
                    else max(anchor, cursor + interval if cursor else anchor)
                )
            return max(anchor, cursor + interval if cursor else anchor)
        return None


def _local_time(timestamp: float, timezone_name: str) -> datetime:
    zone = ZoneInfo(timezone_name or "UTC")
    return datetime.fromtimestamp(timestamp, zone)


def _local_cron_instants(
    year: int,
    month: int,
    day: int,
    hour: int,
    minute: int,
    zone: ZoneInfo,
    policy: CronDstPolicy,
) -> tuple[tuple[datetime, float, Mapping[str, object]], ...]:
    output: list[tuple[datetime, float, Mapping[str, object]]] = []
    folds = (0, 1) if policy is CronDstPolicy.RUN_TWICE else (0,)
    for fold in folds:
        local = datetime(
            year, month, day, hour, minute, tzinfo=zone, fold=fold)
        utc = local.astimezone(timezone.utc)
        round_trip = utc.astimezone(zone)
        if (
            round_trip.year,
            round_trip.month,
            round_trip.day,
            round_trip.hour,
            round_trip.minute,
        ) != (year, month, day, hour, minute):
            continue
        if policy is CronDstPolicy.SKIP_AMBIGUOUS:
            other_fold = datetime(
                year, month, day, hour, minute,
                tzinfo=zone, fold=1 - fold).astimezone(timezone.utc)
            if other_fold != utc:
                continue
        output.append((
            local,
            utc.timestamp(),
            {"fold": fold, "dst_policy": policy.value},
        ))
    return tuple(output)


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(
        len(ordered) - 1,
        max(0, int(round((len(ordered) - 1) * ratio))),
    )
    return round(ordered[index], 3)


__all__ = ["LocalScheduleScheduler"]
