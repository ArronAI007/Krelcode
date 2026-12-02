"""Persistent schedule definitions, occurrences and trigger behavior."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime import (
    AcceptanceContractReference,
    RuntimeTask,
    RuntimeTaskExecutorPort,
    TaskPriority,
    TaskSubmission,
    acceptance_contract_digest,
)
from krelcode.contracts.scheduling import (
    CronDstPolicy,
    CronHourMinuteExpression,
    FixedRateBasis,
    ScheduleDefinition,
    ScheduleMisfirePolicy,
    ScheduleOccurrence,
    ScheduleOccurrenceStatus,
    ScheduleOverlapPolicy,
    ScheduleTriggerType,
)
from krelcode.runtime.execution import (
    LocalScheduleScheduler,
    LocalScheduleStore,
    LocalTaskRuntime,
)
from krelcode.runtime.execution.schedule_scheduler import _local_cron_instants


def _submission(task_id: str = "schedule-template") -> TaskSubmission:
    task = RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="scheduled task",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="scheduled task",
        ),
    )
    return TaskSubmission(
        name="Scheduled task",
        task=task,
        acceptance_ref=AcceptanceContractReference(
            contract_id="acceptance:scheduled",
            digest=acceptance_contract_digest(task.application.acceptance),
        ),
        priority=TaskPriority.NORMAL,
        resume_on_restart=True,
    )


class _ImmediateExecutor(RuntimeTaskExecutorPort):
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, task: RuntimeTask) -> str:
        self.calls.append(task.task_id)
        return "done"


class _BlockingExecutor(RuntimeTaskExecutorPort):
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def execute(self, task: RuntimeTask) -> str:
        self.started.set()
        await asyncio.sleep(30)
        return "never"


def _definition(
    schedule_id: str,
    *,
    trigger: ScheduleTriggerType,
    **changes: object,
) -> ScheduleDefinition:
    return ScheduleDefinition(
        schedule_id=schedule_id,
        name=schedule_id,
        submission=_submission(),
        trigger_type=trigger,
        **changes,
    )


def test_schedule_store_round_trip_and_atomic_claim(tmp_path: Path) -> None:
    path = tmp_path / "schedules.json"
    store = LocalScheduleStore(path)
    definition = _definition(
        "at-task",
        trigger=ScheduleTriggerType.SCHEDULED_AT,
        scheduled_at=time.time() + 60,
    )
    store.upsert_definition(definition)
    occurrence = store.ensure_occurrence(
        ScheduleOccurrence.create(
            schedule_id=definition.schedule_id,
            scheduled_for_utc=float(definition.scheduled_at),
            timezone=definition.timezone,
        ))
    first_store = LocalScheduleStore(path)
    second_store = LocalScheduleStore(path)
    claimed = first_store.claim(
        definition.schedule_id,
        occurrence.occurrence_id,
        claim_id="claim-1",
        now=100.0,
    )
    assert claimed is not None
    assert claimed.status is ScheduleOccurrenceStatus.CLAIMED
    assert second_store.claim(
        definition.schedule_id,
        occurrence.occurrence_id,
        claim_id="claim-2",
        now=101.0,
    ) is None
    assert second_store.claim_conflicts(definition.schedule_id) == 1
    restored = LocalScheduleStore(path).get_definition(definition.schedule_id)
    assert restored is not None
    assert restored.submission.task.message == "scheduled task"


def test_scheduled_at_misfire_skip_and_run_latest(tmp_path: Path) -> None:
    async def scenario() -> None:
        base = time.time()
        skip_store = LocalScheduleStore(tmp_path / "skip.json")
        skip_store.upsert_definition(_definition(
            "skip-once",
            trigger=ScheduleTriggerType.SCHEDULED_AT,
            scheduled_at=base,
            misfire_policy=ScheduleMisfirePolicy.SKIP,
            misfire_grace_seconds=1,
        ))
        skip_executor = _ImmediateExecutor()
        skip_scheduler = LocalScheduleScheduler(
            LocalTaskRuntime(),
            skip_store,
            {"skip-once": skip_executor},
        )
        result = await skip_scheduler.run_once(now=base + 10)
        assert result[0].dispatched_occurrences == 0
        assert result[0].skipped_occurrences == 1
        assert skip_store.list_occurrences()[0].status is (
            ScheduleOccurrenceStatus.SKIPPED)

        latest_store = LocalScheduleStore(tmp_path / "latest.json")
        latest_store.upsert_definition(_definition(
            "latest-once",
            trigger=ScheduleTriggerType.SCHEDULED_AT,
            scheduled_at=base,
            misfire_policy=ScheduleMisfirePolicy.RUN_LATEST,
            misfire_grace_seconds=1,
        ))
        latest_executor = _ImmediateExecutor()
        latest_scheduler = LocalScheduleScheduler(
            LocalTaskRuntime(),
            latest_store,
            {"latest-once": latest_executor},
        )
        result = await latest_scheduler.run_once(now=base + 10)
        assert result[0].dispatched_occurrences == 1
        assert latest_store.list_occurrences()[0].task_id

    asyncio.run(scenario())


def test_schedule_disable_and_prompt_misfire_policy(tmp_path: Path) -> None:
    async def scenario() -> None:
        base = time.time()
        disabled_store = LocalScheduleStore(tmp_path / "disabled.json")
        disabled_store.upsert_definition(_definition(
            "disabled",
            trigger=ScheduleTriggerType.SCHEDULED_AT,
            scheduled_at=base,
            enabled=False,
        ))
        disabled_executor = _ImmediateExecutor()
        disabled_scheduler = LocalScheduleScheduler(
            LocalTaskRuntime(),
            disabled_store,
            {"disabled": disabled_executor},
        )
        disabled = await disabled_scheduler.run_once(now=base + 1)
        assert disabled[0].dispatched_occurrences == 0
        assert disabled_store.list_occurrences() == ()

        prompt_store = LocalScheduleStore(tmp_path / "prompt.json")
        prompt_store.upsert_definition(_definition(
            "prompt",
            trigger=ScheduleTriggerType.SCHEDULED_AT,
            scheduled_at=base,
            misfire_policy=ScheduleMisfirePolicy.PROMPT,
            misfire_grace_seconds=1,
        ))
        prompt_scheduler = LocalScheduleScheduler(
            LocalTaskRuntime(),
            prompt_store,
            {"prompt": _ImmediateExecutor()},
        )
        prompt = await prompt_scheduler.run_once(now=base + 10)
        assert prompt[0].prompt_required_occurrences == 1
        occurrence = prompt_store.list_occurrences()[0]
        assert occurrence.status is (
            ScheduleOccurrenceStatus.PROMPT_REQUIRED)
        resolved = prompt_store.resolve_prompt(
            occurrence.occurrence_id, "run")
        assert resolved.status is ScheduleOccurrenceStatus.PENDING
        dispatched = await prompt_scheduler.run_once(now=base + 11)
        assert dispatched[0].dispatched_occurrences == 1

    asyncio.run(scenario())


def test_claimed_occurrence_recovers_after_submit_before_dispatch_mark(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        base = time.time()
        store = LocalScheduleStore(tmp_path / "recover.json")
        definition = _definition(
            "recover-once",
            trigger=ScheduleTriggerType.SCHEDULED_AT,
            scheduled_at=base,
            misfire_grace_seconds=1_000,
        )
        store.upsert_definition(definition)
        runtime = LocalTaskRuntime()
        scheduler = LocalScheduleScheduler(
            runtime,
            store,
            {"recover-once": _ImmediateExecutor()},
        )
        original = store.mark_dispatched

        def fail_once(*args: object, **kwargs: object) -> object:
            raise RuntimeError("crash after task submit")

        monkeypatch.setattr(store, "mark_dispatched", fail_once)
        with pytest.raises(RuntimeError):
            await scheduler.run_once(now=base + 1)
        occurrence = store.list_occurrences()[0]
        assert occurrence.status is ScheduleOccurrenceStatus.CLAIMED
        assert len(runtime._task_specs) == 1

        monkeypatch.setattr(store, "mark_dispatched", original)
        await scheduler.run_once(now=base + 2)
        occurrence = store.list_occurrences()[0]
        assert occurrence.status is ScheduleOccurrenceStatus.DISPATCHED
        assert len(runtime._task_specs) == 1

    asyncio.run(scenario())


def test_fixed_rate_uses_scheduled_or_completion_basis(tmp_path: Path) -> None:
    async def scenario() -> None:
        base = time.time()
        store = LocalScheduleStore(tmp_path / "fixed.json")
        scheduled = _definition(
            "fixed-scheduled",
            trigger=ScheduleTriggerType.FIXED_RATE,
            start_at=base,
            fixed_rate_seconds=10,
            fixed_rate_basis=FixedRateBasis.SCHEDULED_TIME,
            max_concurrency=4,
            misfire_grace_seconds=1_000,
            misfire_policy=ScheduleMisfirePolicy.RUN_ALL,
        )
        completion = _definition(
            "fixed-completion",
            trigger=ScheduleTriggerType.FIXED_RATE,
            start_at=base,
            fixed_rate_seconds=10,
            fixed_rate_basis=FixedRateBasis.COMPLETION_TIME,
            max_concurrency=4,
            misfire_grace_seconds=1_000,
            misfire_policy=ScheduleMisfirePolicy.RUN_ALL,
        )
        store.upsert_definition(scheduled)
        store.upsert_definition(completion)
        executor = _ImmediateExecutor()
        scheduler = LocalScheduleScheduler(
            LocalTaskRuntime(),
            store,
            {
                scheduled.schedule_id: executor,
                completion.schedule_id: executor,
            },
        )
        results = await scheduler.run_once(now=base + 35)
        by_id = {item.schedule_id: item for item in results}
        assert by_id["fixed-scheduled"].created_occurrences == 4
        assert by_id["fixed-completion"].created_occurrences == 1

    asyncio.run(scenario())


def test_fixed_rate_run_latest_dispatches_only_latest_missed(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        base = time.time()
        store = LocalScheduleStore(tmp_path / "latest.json")
        definition = _definition(
            "fixed-latest",
            trigger=ScheduleTriggerType.FIXED_RATE,
            start_at=base,
            fixed_rate_seconds=10,
            max_concurrency=4,
            misfire_grace_seconds=1,
            misfire_policy=ScheduleMisfirePolicy.RUN_LATEST,
        )
        store.upsert_definition(definition)
        scheduler = LocalScheduleScheduler(
            LocalTaskRuntime(),
            store,
            {"fixed-latest": _ImmediateExecutor()},
        )
        result = await scheduler.run_once(now=base + 35)
        assert result[0].dispatched_occurrences == 1
        assert result[0].skipped_occurrences == 3
        dispatched = [
            item for item in store.list_occurrences()
            if item.dispatched_at > 0
        ]
        assert len(dispatched) == 1
        assert dispatched[0].scheduled_for_utc == pytest.approx(base + 30)

    asyncio.run(scenario())


def test_schedule_metrics_track_latency_and_acceptance(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        base = time.time()
        store = LocalScheduleStore(tmp_path / "metrics.json")
        definition = _definition(
            "metrics",
            trigger=ScheduleTriggerType.SCHEDULED_AT,
            scheduled_at=base + 1,
            misfire_grace_seconds=100,
        )
        store.upsert_definition(definition)
        runtime = LocalTaskRuntime()
        scheduler = LocalScheduleScheduler(
            runtime,
            store,
            {"metrics": _ImmediateExecutor()},
        )
        await scheduler.run_once(now=base + 2)
        occurrence = store.list_occurrences()[0]
        assert occurrence.task_id
        await runtime.wait(occurrence.task_id)
        await scheduler.run_once(now=base + 3)
        metrics = scheduler.metrics("metrics", now=base + 3)
        assert metrics.completed == 1
        assert metrics.dispatched == 1
        assert metrics.scheduled_acceptance_rate == 1.0
        assert metrics.trigger_latency_p50_ms >= 900.0
        assert metrics.next_due_at is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        (ScheduleOverlapPolicy.QUEUE, ScheduleOccurrenceStatus.PENDING),
        (ScheduleOverlapPolicy.SKIP, ScheduleOccurrenceStatus.SKIPPED),
        (ScheduleOverlapPolicy.COALESCE_LATEST, ScheduleOccurrenceStatus.REPLACED),
    ],
)
def test_fixed_rate_overlap_policies(
    tmp_path: Path,
    policy: ScheduleOverlapPolicy,
    expected: ScheduleOccurrenceStatus,
) -> None:
    async def scenario() -> None:
        base = time.time()
        store = LocalScheduleStore(tmp_path / f"{policy.value}.json")
        definition = _definition(
            "overlap",
            trigger=ScheduleTriggerType.FIXED_RATE,
            start_at=base,
            fixed_rate_seconds=10,
            max_concurrency=1,
            overlap_policy=policy,
            misfire_grace_seconds=1_000,
            misfire_policy=ScheduleMisfirePolicy.RUN_ALL,
        )
        store.upsert_definition(definition)
        executor = _BlockingExecutor()
        scheduler = LocalScheduleScheduler(
            LocalTaskRuntime(max_concurrency=2),
            store,
            {"overlap": executor},
        )
        await scheduler.run_once(now=base + 35)
        await scheduler.run_once(now=base + 36)
        statuses = [item.status for item in store.list_occurrences()]
        if policy is ScheduleOverlapPolicy.QUEUE:
            assert statuses.count(ScheduleOccurrenceStatus.DISPATCHED) == 1
            assert statuses.count(expected) >= 1
        else:
            assert expected in statuses
            if policy is ScheduleOverlapPolicy.COALESCE_LATEST:
                replaced = [
                    item for item in store.list_occurrences()
                    if item.status is ScheduleOccurrenceStatus.REPLACED
                ]
                assert replaced
                assert all(item.replaced_by_id for item in replaced)

    asyncio.run(scenario())


def test_cron_hour_minute_subset_and_dst_resolution() -> None:
    expression = CronHourMinuteExpression.parse("30 9 * * *")
    assert expression.hours == (9,)
    assert expression.minutes == (30,)
    with pytest.raises(ValueError):
        CronHourMinuteExpression.parse("30 9 * * 1")

    new_york = ZoneInfo("America/New_York")
    spring_gap = _local_cron_instants(
        2026, 3, 8, 2, 30, new_york, CronDstPolicy.ONCE)
    assert spring_gap == ()
    fall_once = _local_cron_instants(
        2026, 11, 1, 1, 30, new_york, CronDstPolicy.ONCE)
    fall_twice = _local_cron_instants(
        2026, 11, 1, 1, 30, new_york, CronDstPolicy.RUN_TWICE)
    fall_skip = _local_cron_instants(
        2026, 11, 1, 1, 30, new_york, CronDstPolicy.SKIP_AMBIGUOUS)
    assert len(fall_once) == 1
    assert len(fall_twice) == 2
    assert fall_skip == ()


def test_cron_occurrence_preserves_local_and_utc_identity(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        zone = ZoneInfo("Asia/Shanghai")
        start_local = datetime(2026, 1, 1, 9, 30, tzinfo=zone)
        now_local = datetime(2026, 1, 2, 9, 30, tzinfo=zone)
        start = start_local.timestamp()
        now = now_local.timestamp()
        store = LocalScheduleStore(tmp_path / "cron.json")
        definition = _definition(
            "cron",
            trigger=ScheduleTriggerType.CRON,
            start_at=start,
            cron_expression="30 9 * * *",
            timezone="Asia/Shanghai",
            max_concurrency=4,
            misfire_grace_seconds=1_000_000,
            misfire_policy=ScheduleMisfirePolicy.RUN_ALL,
        )
        store.upsert_definition(definition)
        scheduler = LocalScheduleScheduler(
            LocalTaskRuntime(),
            store,
            {"cron": _ImmediateExecutor()},
        )
        await scheduler.run_once(now=now + 1)
        occurrences = store.list_occurrences("cron")
        assert occurrences
        for item in occurrences:
            local = datetime.fromtimestamp(
                item.scheduled_for_utc, zone)
            assert local.hour == 9
            assert local.minute == 30
            assert item.scheduled_local
            assert item.expression == "30 9 * * *"
        first_state_id = _local_cron_instants(
            2026, 1, 1, 9, 30, zone, CronDstPolicy.ONCE)[0][1]
        assert any(
            abs(item.scheduled_for_utc - first_state_id) < 0.001
            for item in occurrences
        )

    asyncio.run(scenario())
