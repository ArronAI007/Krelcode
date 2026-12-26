"""Persistent prepare/commit recovery for cross-store changes."""

from __future__ import annotations

from pathlib import Path

import pytest

from krelcode.contracts.durable_commit import DurableCommitStatus
from krelcode.contracts.state_objects import CrossStoreCommitPlan
from krelcode.scheduling.runtime.state_consistency import DurableCrossStoreCommitCoordinator
from krelcode.state.storage.durable_commit_store import LocalDurableCommitStore


class SimulatedCrash(BaseException):
    pass


def test_cross_store_commit_recovers_after_process_crash(
    tmp_path: Path,
) -> None:
    journal = LocalDurableCommitStore(tmp_path / "commits.json")
    coordinator = DurableCrossStoreCommitCoordinator(
        journal, owner="worker-a")
    applied: set[str] = set()

    def apply(component: str):
        def run() -> None:
            applied.add(component)
        return run

    def crash() -> None:
        raise SimulatedCrash("process died before child task commit")

    plan = CrossStoreCommitPlan(
        plan_id="session-plan",
        session_id="session-1",
        task_ids=("parent-task", "child-task"),
        atomic_components=(
            "business_document",
            "child_task",
            "parent_task",
        ),
        expected_revisions={
            "business_document": "doc-v1",
            "child_task": "child-v1",
            "parent_task": "parent-v1",
        },
        component_manifests={
            "business_document": {
                "document_id": "repair-1",
                "generation": 2,
            },
            "child_task": {
                "task_id": "child-task",
                "sequence": 8,
            },
            "parent_task": {
                "task_id": "parent-task",
                "sequence": 12,
            },
        },
    )
    operations = {
        "business_document": apply("business_document"),
        "child_task": crash,
        "parent_task": apply("parent_task"),
    }
    with pytest.raises(SimulatedCrash):
        coordinator.commit(
            plan,
            atomic_operations=operations,
            revision_readers={
                "business_document": lambda: "doc-v1",
                "child_task": lambda: "child-v1",
                "parent_task": lambda: "parent-v1",
            },
        )

    pending = journal.list_pending()
    assert len(pending) == 1
    record = pending[0]
    assert record.status is DurableCommitStatus.COMMITTING
    assert record.completed_components == ("business_document",)
    assert record.session_id == "session-1"
    assert record.task_ids == ("parent-task", "child-task")
    assert record.component_manifests["parent_task"]["sequence"] == 12

    restarted = DurableCrossStoreCommitCoordinator(
        LocalDurableCommitStore(tmp_path / "commits.json"),
        owner="worker-b",
    )
    results = restarted.recover_pending(
        atomic_operations={
            "business_document": apply("business_document"),
            "child_task": apply("child_task"),
            "parent_task": apply("parent_task"),
        },
        revision_readers={
            "business_document": lambda: "doc-v1",
            "child_task": lambda: "child-v1",
            "parent_task": lambda: "parent-v1",
        },
    )

    assert len(results) == 1
    assert results[0].committed
    assert applied == {
        "business_document",
        "child_task",
        "parent_task",
    }
    restored = journal.get(record.transaction_id)
    assert restored is not None
    assert restored.status is DurableCommitStatus.COMMITTED


def test_cross_store_revision_conflict_requires_attention(
    tmp_path: Path,
) -> None:
    journal = LocalDurableCommitStore(tmp_path / "commits.json")
    coordinator = DurableCrossStoreCommitCoordinator(journal)
    executed: list[str] = []
    result = coordinator.commit(
        CrossStoreCommitPlan(
            plan_id="conflict-plan",
            session_id="session-1",
            atomic_components=("document",),
            expected_revisions={"document": "v1"},
        ),
        atomic_operations={
            "document": lambda: executed.append("document"),
        },
        revision_readers={"document": lambda: "v2"},
    )

    assert not result.committed
    assert not executed
    assert result.metadata["status"] == "needs_attention"


def test_cross_store_adopting_state_retries_view_invalidation(
    tmp_path: Path,
) -> None:
    journal = LocalDurableCommitStore(tmp_path / "commits.json")
    coordinator = DurableCrossStoreCommitCoordinator(journal)
    applied: list[str] = []
    invalidated: list[str] = []

    def crash_invalidation(object_id: str) -> None:
        raise SimulatedCrash(f"crash before invalidating {object_id}")

    plan = CrossStoreCommitPlan(
        plan_id="adopting-plan",
        session_id="session-1",
        task_ids=("task-1",),
        atomic_components=("task_event",),
        derived_invalidation=("task-1",),
    )
    with pytest.raises(SimulatedCrash):
        coordinator.commit(
            plan,
            atomic_operations={
                "task_event": lambda: applied.append("task_event"),
            },
            invalidate=crash_invalidation,
        )

    pending = journal.list_pending()
    assert len(pending) == 1
    assert pending[0].status is DurableCommitStatus.ADOPTING
    assert pending[0].completed_components == ("task_event",)

    results = DurableCrossStoreCommitCoordinator(
        LocalDurableCommitStore(tmp_path / "commits.json")
    ).recover_pending(
        atomic_operations={
            "task_event": lambda: applied.append("task_event"),
        },
        invalidate=invalidated.append,
    )
    assert len(results) == 1
    assert results[0].committed
    assert applied == ["task_event"]
    assert invalidated == ["task-1"]
