"""Due-time, misfire and overlap calculation for schedule occurrences."""

# mypy: disable-error-code="attr-defined,no-any-return,has-type,override"

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from krelcode.contracts.scheduling import CronDstPolicy, CronHourMinuteExpression, FixedRateBasis, ScheduleDefinition, ScheduleLease, ScheduleMisfirePolicy, ScheduleOccurrence, ScheduleOccurrenceStatus, ScheduleOverlapPolicy, ScheduleTriggerType

from .schedule_time import _local_cron_instants, _local_time, _percentile


class ScheduleDueCalculationMixin:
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
