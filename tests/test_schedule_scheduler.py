"""Persistent schedule definitions, occurrences and trigger behavior."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_task import (
    AcceptanceContractReference,
    RuntimeTask,
    TaskPriority,
    TaskSubmission,
    acceptance_contract_digest,
)
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.scheduling import (
    CronDstPolicy,
    CronHourMinuteExpression,
    FixedRateBasis,
    ScheduleDefinition,
    ScheduleFenceConflict,
    ScheduleLeaseConflict,
    ScheduleMisfirePolicy,
    ScheduleOccurrence,
    ScheduleOccurrenceStatus,
    ScheduleOverlapPolicy,
    ScheduleTriggerType,
    TriggerEnvelope,
    TriggerProducerPort,
    TriggerSource,
)
from krelcode.scheduling.runtime.execution import LocalScheduleLeaseStore, LocalScheduleScheduler, LocalScheduleStore, LocalTaskRuntime
from krelcode.scheduling.runtime.execution.schedule_scheduler import _local_cron_instants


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


class _FakeTriggerProducer:
    def __init__(self, envelopes: list[TriggerEnvelope]) -> None:
        self.envelopes = list(envelopes)

    async def poll_triggers(
        self,
        *,
        limit: int = 100,
    ) -> list[TriggerEnvelope]:
        return self.envelopes[:max(0, limit)]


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


def test_local_schedule_lease_blocks_live_owner_and_advances_epoch(
    tmp_path: Path,
) -> None:
    path = tmp_path / "scheduler-lease.json"
    first = LocalScheduleLeaseStore(path)
    second = LocalScheduleLeaseStore(path)
    lease = first.acquire_lease(
        scope_id="schedule-dispatcher",
        owner_id="scheduler-a",
        lease_id="lease-a",
        ttl_seconds=10,
        now=100.0,
    )
    assert lease.execution_epoch == 1
    with pytest.raises(ScheduleLeaseConflict):
        second.acquire_lease(
            scope_id="schedule-dispatcher",
            owner_id="scheduler-b",
            lease_id="lease-b",
            ttl_seconds=10,
            now=105.0,
        )
    renewed = first.heartbeat_lease(
        scope_id=lease.scope_id,
        fence_token=lease.fence_token,
        ttl_seconds=10,
        now=105.0,
    )
    assert renewed.expires_at == 115.0
    takeover = second.acquire_lease(
        scope_id="schedule-dispatcher",
        owner_id="scheduler-b",
        lease_id="lease-b",
        ttl_seconds=10,
        now=116.0,
    )
    assert takeover.execution_epoch == 2
    assert takeover.fence_token != lease.fence_token
    with pytest.raises(ScheduleFenceConflict):
        first.heartbeat_lease(
            scope_id=lease.scope_id,
            fence_token=lease.fence_token,
            ttl_seconds=10,
            now=117.0,
        )


def test_scheduler_run_once_fails_closed_when_scope_lease_is_held(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        base = time.time()
        store = LocalScheduleStore(tmp_path / "lease-held-schedules.json")
        lease_store = LocalScheduleLeaseStore(
            tmp_path / "lease-held-scheduler.json")
        definition = _definition(
            "lease-held",
            trigger=ScheduleTriggerType.SCHEDULED_AT,
            scheduled_at=base,
        )
        store.upsert_definition(definition)
        first = LocalScheduleScheduler(
            LocalTaskRuntime(),
            store,
            {"lease-held": _ImmediateExecutor()},
            owner_id="scheduler-a",
            lease_store=lease_store,
        )
        second = LocalScheduleScheduler(
            LocalTaskRuntime(),
            store,
            {"lease-held": _ImmediateExecutor()},
            owner_id="scheduler-b",
            lease_store=lease_store,
        )
        held = await first.acquire_scope_lease()
        assert held is not None
        with pytest.raises(ScheduleLeaseConflict):
            await second.run_once(now=base + 1)
        assert store.list_occurrences() == ()
        await first.release_scope_lease(held)

    asyncio.run(scenario())


def test_stale_dispatcher_fence_cannot_mutate_reclaimed_occurrence(
    tmp_path: Path,
) -> None:
    store = LocalScheduleStore(tmp_path / "fenced-schedules.json")
    lease_store = LocalScheduleLeaseStore(
        tmp_path / "fenced-scheduler-lease.json")
    definition = _definition(
        "fenced",
        trigger=ScheduleTriggerType.SCHEDULED_AT,
        scheduled_at=100.0,
    )
    store.upsert_definition(definition)
    occurrence = store.ensure_occurrence(ScheduleOccurrence.create(
        schedule_id=definition.schedule_id,
        scheduled_for_utc=100.0,
    ))
    first = lease_store.acquire_lease(
        scope_id="schedule-dispatcher",
        owner_id="scheduler-a",
        lease_id="lease-a",
        ttl_seconds=10,
        now=100.0,
    )
    claimed = store.claim(
        definition.schedule_id,
        occurrence.occurrence_id,
        claim_id="claim-a",
        now=101.0,
        dispatcher_epoch=first.execution_epoch,
        fence_token=first.fence_token,
    )
    assert claimed is not None
    second = lease_store.acquire_lease(
        scope_id="schedule-dispatcher",
        owner_id="scheduler-b",
        lease_id="lease-b",
        ttl_seconds=10,
        now=111.0,
    )
    reclaimed = store.claim(
        definition.schedule_id,
        occurrence.occurrence_id,
        claim_id="claim-b",
        now=112.0,
        dispatcher_epoch=second.execution_epoch,
        fence_token=second.fence_token,
        reclaim_unbound=True,
    )
    assert reclaimed is not None
    assert reclaimed.fence_token == second.fence_token
    store.set_cursor(
        definition.schedule_id,
        100.0,
        expected_fence_token=second.fence_token,
        dispatcher_epoch=second.execution_epoch,
    )
    with pytest.raises(ScheduleFenceConflict):
        store.set_cursor(
            definition.schedule_id,
            101.0,
            expected_fence_token=first.fence_token,
            dispatcher_epoch=first.execution_epoch,
        )
    with pytest.raises(ScheduleFenceConflict):
        store.mark_dispatched(
            occurrence.occurrence_id,
            task_id="task-stale",
            expected_fence_token=first.fence_token,
            dispatcher_epoch=first.execution_epoch,
        )
    dispatched = store.mark_dispatched(
        occurrence.occurrence_id,
        task_id="task-current",
        expected_fence_token=second.fence_token,
        dispatcher_epoch=second.execution_epoch,
    )
    assert dispatched.status is ScheduleOccurrenceStatus.DISPATCHED
    with pytest.raises(ScheduleFenceConflict):
        store.mark_failed(
            occurrence.occurrence_id,
            reason="stale failure",
            expected_fence_token=first.fence_token,
            dispatcher_epoch=first.execution_epoch,
        )
    with pytest.raises(ScheduleFenceConflict):
        store.mark_completed(
            occurrence.occurrence_id,
            expected_fence_token=first.fence_token,
            dispatcher_epoch=first.execution_epoch,
        )

    lease_store.release_lease(
        scope_id=second.scope_id,
        fence_token=second.fence_token,
    )
    third = lease_store.acquire_lease(
        scope_id="schedule-dispatcher",
        owner_id="scheduler-c",
        lease_id="lease-c",
        ttl_seconds=10,
        now=120.0,
    )
    adopted = store.adopt_claim(
        occurrence.occurrence_id,
        dispatcher_epoch=third.execution_epoch,
        fence_token=third.fence_token,
        expected_task_id="task-current",
    )
    assert adopted is not None
    with pytest.raises(ScheduleFenceConflict):
        store.mark_completed(
            occurrence.occurrence_id,
            expected_fence_token=second.fence_token,
            dispatcher_epoch=second.execution_epoch,
        )
    completed = store.mark_completed(
        occurrence.occurrence_id,
        expected_fence_token=third.fence_token,
        dispatcher_epoch=third.execution_epoch,
    )
    assert completed.status is ScheduleOccurrenceStatus.COMPLETED


def test_trigger_producer_port_emits_unified_task_submission() -> None:
    async def scenario() -> None:
        submission = _submission("event-template")
        producer: TriggerProducerPort = _FakeTriggerProducer([
            TriggerEnvelope(
                trigger_id="event-1",
                source=TriggerSource.INTERNAL_EVENT,
                submission=submission,
                metadata={"cursor": 7},
            )
        ])
        envelopes = await producer.poll_triggers(limit=1)
        assert len(envelopes) == 1
        assert envelopes[0].source is TriggerSource.INTERNAL_EVENT
        assert envelopes[0].submission.task.task_id == "event-template"
        assert envelopes[0].metadata["cursor"] == 7

    asyncio.run(scenario())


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


def test_fenced_scheduler_reclaims_unbound_claim_and_reuses_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        base = time.time()
        store = LocalScheduleStore(tmp_path / "fenced-recover.json")
        lease_store = LocalScheduleLeaseStore(
            tmp_path / "fenced-recover-lease.json")
        definition = _definition(
            "fenced-recover-once",
            trigger=ScheduleTriggerType.SCHEDULED_AT,
            scheduled_at=base,
            misfire_grace_seconds=1_000,
        )
        store.upsert_definition(definition)
        runtime = LocalTaskRuntime()
        first = LocalScheduleScheduler(
            runtime,
            store,
            {"fenced-recover-once": _ImmediateExecutor()},
            owner_id="scheduler-a",
            lease_store=lease_store,
        )
        original = store.mark_dispatched

        def fail_once(*args: object, **kwargs: object) -> object:
            raise RuntimeError("crash after task submit")

        monkeypatch.setattr(store, "mark_dispatched", fail_once)
        with pytest.raises(RuntimeError):
            await first.run_once(now=base + 1)
        claimed = store.list_occurrences()[0]
        assert claimed.status is ScheduleOccurrenceStatus.CLAIMED
        assert claimed.task_id == ""
        assert len(runtime._task_specs) == 1

        monkeypatch.setattr(store, "mark_dispatched", original)
        second = LocalScheduleScheduler(
            runtime,
            store,
            {"fenced-recover-once": _ImmediateExecutor()},
            owner_id="scheduler-b",
            lease_store=lease_store,
        )
        await second.run_once(now=base + 2)
        recovered = store.list_occurrences()[0]
        assert recovered.status is ScheduleOccurrenceStatus.DISPATCHED
        assert recovered.task_id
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


def test_schedule_metrics_report_runtime_completion_not_business_outcome(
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
        task_spec = runtime._task_specs[occurrence.task_id]
        assert task_spec.metadata["trigger_idempotency_scope"] == (
            "task_submission_only")
        assert task_spec.metadata["side_effect_deduplication"] == (
            "resource_receipt_required")
        await runtime.wait(occurrence.task_id)
        await scheduler.run_once(now=base + 3)
        metrics = scheduler.metrics("metrics", now=base + 3)
        assert metrics.completed == 1
        assert metrics.dispatched == 1
        assert metrics.runtime_completion_rate == 1.0
        assert metrics.business_outcome_rate is None
        assert metrics.metadata["completion_basis"] == (
            "runtime_task_status")
        assert metrics.metadata["business_outcome_available"] is False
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


def test_wire_schedule_scheduler_exposes_snapshot_and_closes(tmp_path: Path) -> None:
    from krelcode.decision.agent.turn.entry.loop import AgentLoop
    from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
    from krelcode.scheduling.bootstrap.application_stages.core_execution import wire_schedule_scheduler
    from krelcode.core.layout import WorkspaceLayout
    from krelcode.decision.llm.providers.mock import MockProvider
    from krelcode.scheduling.runtime.execution.runtime_snapshot import TaskRuntimeSnapshot
    from krelcode.execution.safety.policy import AllowAllPolicy
    from krelcode.execution.safety.tool_context import ToolContext
    from krelcode.execution.tools.registry import ToolRegistry

    async def scenario() -> None:
        layout = WorkspaceLayout.for_workspace(tmp_path)
        store = LocalScheduleStore(layout.schedule_definitions)
        store.upsert_definition(_definition(
            "future",
            trigger=ScheduleTriggerType.SCHEDULED_AT,
            scheduled_at=time.time() + 3600,
        ))
        loop = AgentLoop(
            llm=MockProvider(scripted=[]),
            registry=ToolRegistry(),
            tool_context=ToolContext(
                workspace_root=tmp_path, sandbox_enabled=False),
            policy=AllowAllPolicy(),
            system_prompt="SYS",
        )
        task_runtime = LocalTaskRuntime(state_path=tmp_path / "tasks.json")
        runtime = AgentRuntime(loop, task_runtime=task_runtime)
        provider = wire_schedule_scheduler(runtime, task_runtime, tmp_path)
        assert provider is not None
        values = provider()
        assert values["definitions"] == 1
        assert values["enabled"] == 1
        assert values["running"] is True

        snapshot = TaskRuntimeSnapshot(
            task_runtime, schedule_metrics_provider=provider).snapshot()
        schedules = snapshot.schedules
        assert schedules is not None
        assert schedules.definitions == 1
        assert schedules.enabled == 1
        payload = snapshot.as_dict()["schedules"]
        assert isinstance(payload, dict)
        assert payload["running"] is True

        await runtime.close()
        assert provider()["running"] is False

    asyncio.run(scenario())
