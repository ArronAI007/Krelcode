"""AutoDream background jobs reuse the derived-view outbox."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.derived_view import DerivedJobStatus, DerivedViewKind
from krelcode.core.events import EventBus, RunFinished
from krelcode.session.memory import MemoryStore
from krelcode.session.memory_dream import (
    DREAM_VIEW_ID,
    DreamKind,
    MemoryDreamCoordinator,
    MemoryDreamScheduler,
    MemoryDreamStore,
)


def _store(root: Path) -> MemoryStore:
    return MemoryStore(root, user_path=root / "user.jsonl")


def test_auto_dream_enqueue_and_process_is_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.add("项目使用 pytest")
    store.add("项目使用 pytest")
    coordinator = MemoryDreamCoordinator(store, MemoryDreamStore(tmp_path))
    assert coordinator.outbox is not None

    job = coordinator.enqueue_auto_dream()
    assert job is not None
    assert job.view_id == DREAM_VIEW_ID
    assert job.kind is DerivedViewKind.CUSTOM
    duplicate = coordinator.enqueue_auto_dream()
    assert duplicate is not None and duplicate.job_id == job.job_id

    created = coordinator.process_pending()
    assert any(item.kind is DreamKind.MERGE_DUPLICATES for item in created)
    jobs = coordinator.outbox.jobs(view_id=DREAM_VIEW_ID)
    assert jobs[0].job_id == job.job_id
    assert jobs[0].status is DerivedJobStatus.SUCCEEDED
    assert coordinator.process_pending() == ()
    assert coordinator.queue_metrics()["pending_jobs"] == 0


def test_auto_dream_failed_job_retries_then_dead_letters(
    tmp_path: Path, monkeypatch
) -> None:
    store = _store(tmp_path)
    store.add("项目使用 pytest")
    coordinator = MemoryDreamCoordinator(store, MemoryDreamStore(tmp_path))

    def broken_plan(_entries):
        raise RuntimeError("planner exploded")

    monkeypatch.setattr(coordinator.planner, "plan", broken_plan)
    job = coordinator.enqueue_auto_dream()
    assert job is not None
    assert coordinator.process_pending(retry_delay_ms=0, max_attempts=2) == ()
    pending = coordinator.outbox.jobs(
        view_id=DREAM_VIEW_ID, statuses=(DerivedJobStatus.PENDING,))
    assert len(pending) == 1
    assert pending[0].attempts == 1
    assert "planner exploded" in pending[0].last_error

    assert coordinator.process_pending(retry_delay_ms=0, max_attempts=2) == ()
    dead = coordinator.outbox.jobs(
        view_id=DREAM_VIEW_ID, statuses=(DerivedJobStatus.DEAD,))
    assert len(dead) == 1
    assert dead[0].attempts == 2
    assert coordinator.queue_metrics()["failed_jobs"] == 1


def test_auto_dream_scheduler_enqueues_and_processes_outbox_job(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = _store(tmp_path)
        store.add("项目使用 pytest")
        store.add("项目使用 pytest")
        coordinator = MemoryDreamCoordinator(store, MemoryDreamStore(tmp_path))
        bus = EventBus()
        scheduler = MemoryDreamScheduler(coordinator, bus=bus, idle_seconds=1.0)
        scheduler.idle_seconds = 0.01
        try:
            await bus.emit(RunFinished(final_text="done", turn_id="turn-1"))
            for _ in range(100):
                await asyncio.sleep(0.01)
                jobs = coordinator.outbox.jobs(view_id=DREAM_VIEW_ID)
                if any(job.status is DerivedJobStatus.SUCCEEDED for job in jobs):
                    break
            jobs = coordinator.outbox.jobs(view_id=DREAM_VIEW_ID)
            assert jobs
            assert jobs[0].status is DerivedJobStatus.SUCCEEDED
            assert coordinator.dream_store.list()
        finally:
            await scheduler.close()

    asyncio.run(scenario())


def test_auto_dream_scheduler_startup_drain_processes_orphan_job(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = _store(tmp_path)
        store.add("项目使用 pytest")
        store.add("项目使用 pytest")
        coordinator = MemoryDreamCoordinator(store, MemoryDreamStore(tmp_path))
        orphan = coordinator.enqueue_auto_dream()
        assert orphan is not None
        bus = EventBus()
        scheduler = MemoryDreamScheduler(coordinator, bus=bus, idle_seconds=30.0)
        try:
            scheduler.start_startup_drain(limit=2)
            for _ in range(200):
                await asyncio.sleep(0.01)
                jobs = coordinator.outbox.jobs(view_id=DREAM_VIEW_ID)
                if jobs and jobs[0].status is DerivedJobStatus.SUCCEEDED:
                    break
            jobs = coordinator.outbox.jobs(view_id=DREAM_VIEW_ID)
            assert jobs[0].job_id == orphan.job_id
            assert jobs[0].status is DerivedJobStatus.SUCCEEDED
            assert coordinator.dream_store.list()
        finally:
            await scheduler.close()

    asyncio.run(scenario())


def test_auto_dream_failure_emits_governance_event_and_metrics(
    tmp_path: Path, monkeypatch
) -> None:
    from krelcode.core.context_events import MemoryGovernanceChanged
    from krelcode.session.commands.handlers.memory_governance_ops import (
        metrics_result,
    )

    async def scenario() -> None:
        store = _store(tmp_path)
        store.add("项目使用 pytest")
        coordinator = MemoryDreamCoordinator(store, MemoryDreamStore(tmp_path))

        def broken_plan(_entries):
            raise RuntimeError("planner exploded")

        monkeypatch.setattr(coordinator.planner, "plan", broken_plan)
        coordinator.enqueue_auto_dream()
        events: list[object] = []

        async def capture(event: object) -> None:
            events.append(event)

        bus = EventBus()
        bus.subscribe(capture)
        scheduler = MemoryDreamScheduler(coordinator, bus=bus, idle_seconds=30.0)
        try:
            scheduler.start_startup_drain()
            for _ in range(200):
                await asyncio.sleep(0.01)
                if any(
                    isinstance(event, MemoryGovernanceChanged)
                    and event.action == "dream_job_retry"
                    for event in events
                ):
                    break
            failures = [
                event for event in events
                if isinstance(event, MemoryGovernanceChanged)
                and event.kind == "dream_job"
            ]
            assert failures
            assert failures[0].action == "dream_job_retry"
            assert "planner exploded" in failures[0].reason
            assert failures[0].memory_id == failures[0].affected_ids[0]
        finally:
            await scheduler.close()

    asyncio.run(scenario())
    metrics = metrics_result(
        _store(tmp_path),
        dream=MemoryDreamCoordinator(_store(tmp_path), MemoryDreamStore(tmp_path)),
    )
    rendered = "\n".join(metrics.output)
    assert "auto-dream outbox" in rendered
    assert "pending=" in rendered
