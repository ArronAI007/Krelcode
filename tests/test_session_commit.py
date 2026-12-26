"""Session commits spanning a business document and multiple Tasks."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.contracts.business_document import (
    BusinessDocument,
    BusinessDocumentPatch,
    BusinessDocumentSchema,
)
from krelcode.contracts.durable_commit import DurableCommitStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.session_commit import (
    SessionCommitRequest,
    SessionTaskUpdate,
)
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.session_commit import SessionCommitService
from krelcode.scheduling.runtime.state_consistency import DurableCrossStoreCommitCoordinator
from krelcode.state.storage.business_document_store import LocalBusinessDocumentStore
from krelcode.state.storage.durable_commit_store import LocalDurableCommitStore
from krelcode.state.storage.session_commit_store import LocalSessionCommitStore, SessionCommitRequestConflict
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


class SimulatedCrash(BaseException):
    pass


class ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return f"done:{task.task_id}"


class RecordingNotificationSink:
    def __init__(self) -> None:
        self.notifications: list[object] = []

    def publish(self, notification: object) -> None:
        self.notifications.append(notification)


def _task(task_id: str, *, parent_task_id: str = "") -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        parent_task_id=parent_task_id,
        root_task_id="parent-task" if parent_task_id else "",
        origin_session_id="session-1",
        turn_id=f"turn-{task_id}",
        message=task_id,
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal=task_id,
        ),
    )


def _document_store(path: Path) -> LocalBusinessDocumentStore:
    store = LocalBusinessDocumentStore(path)
    store.register_schema(BusinessDocumentSchema(
        kind="repair-plan",
        current_version=1,
        owner="alice",
        write_principals=("coder",),
    ))
    if store.get("repair-1") is None:
        store.create(BusinessDocument(
            document_id="repair-1",
            kind="repair-plan",
            schema_version=1,
            generation=0,
            data={"files": [], "verification": "pending"},
            owner="alice",
            session_id="session-1",
            task_ids=("parent-task",),
        ))
    return store


def _agent_runtime(
    tmp_path: Path,
    task_runtime: LocalTaskRuntime,
    documents: LocalBusinessDocumentStore,
    session_commit: SessionCommitService | None = None,
) -> AgentRuntime:
    loop = AgentLoop(
        llm=object(),  # type: ignore[arg-type]
        registry=ToolRegistry([]),
        tool_context=ToolContext(
            workspace_root=tmp_path,
            sandbox_enabled=False,
        ),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    return AgentRuntime(
        loop,
        task_runtime=task_runtime,
        business_documents=documents,
        session_commit=session_commit,
    )


def _request(
    runtime: LocalTaskRuntime,
    *,
    request_id: str = "commit-request-1",
) -> SessionCommitRequest:
    child = runtime.inspect("child-task")
    parent = runtime.inspect("parent-task")
    return SessionCommitRequest(
        request_id=request_id,
        session_id="session-1",
        actor_id="coder",
        document_patch=BusinessDocumentPatch(
            document_id="repair-1",
            expected_generation=0,
            schema_version=1,
            set_fields={
                "files": ["src/a.py", "src/b.py"],
                "verification": "passed",
            },
            actor_id="coder",
            task_id="parent-task",
        ),
        task_updates=(
            SessionTaskUpdate(
                task_id="child-task",
                expected_sequence=child.sequence,
                event_type="session_node_completed",
                payload={"node_id": "repair-worker"},
                require_terminal=True,
            ),
            SessionTaskUpdate(
                task_id="parent-task",
                expected_sequence=parent.sequence,
                event_type="session_workflow_progress",
                payload={"completed_nodes": ["repair-worker"]},
            ),
        ),
    )


def test_session_commit_updates_document_child_and_parent(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(
            state_path=tmp_path / "runtime" / "tasks.json")
        parent = runtime.submit(
            _task("parent-task"), ImmediateExecutor())
        child = runtime.submit(
            _task("child-task", parent_task_id="parent-task"),
            ImmediateExecutor(),
        )
        await parent.wait()
        await child.wait()

        documents = _document_store(
            tmp_path / "runtime" / "documents.json")
        journal = LocalDurableCommitStore(
            tmp_path / "runtime" / "commits.json")
        envelopes = LocalSessionCommitStore(
            tmp_path / "runtime" / "session-commits.json")
        harness = _agent_runtime(
            tmp_path,
            runtime,
            documents,
            SessionCommitService(
                DurableCrossStoreCommitCoordinator(journal),
                documents,
                runtime,
                envelopes,
            ),
        )
        assert runtime.record_progress(
            "parent-task",
            {"message": "child task completed"},
            key="workflow-progress",
        ) == 0
        request = _request(runtime)
        result = harness.commit_session_changes(request)

        assert result.committed
        assert result.atomic_components == (
            "business_document",
            "task:child-task",
            "task:parent-task",
        )
        document = documents.get("repair-1")
        assert document is not None
        assert document.generation == 1
        assert document.data["verification"] == "passed"
        for task_id in ("child-task", "parent-task"):
            events = runtime.read_events(task_id)
            commit_event = next(
                event for event in events
                if event.get("event_id") == (
                    f"commit-request-1:task:{task_id}")
            )
            payload = commit_event["payload"]
            reference = payload["business_documents"][0]
            assert reference["document_id"] == "repair-1"
            assert reference["generation"] == 1
        parent_events = runtime.read_events("parent-task")
        progress_index = next(
            index for index, event in enumerate(parent_events)
            if event.get("event_type") == "task_progress"
        )
        commit_index = next(
            index for index, event in enumerate(parent_events)
            if event.get("event_id") == (
                "commit-request-1:task:parent-task")
        )
        assert progress_index < commit_index
        record = journal.list_all()[0]
        assert record.session_id == "session-1"
        assert record.task_ids == ("child-task", "parent-task")
        assert record.status is DurableCommitStatus.COMMITTED
        committed = envelopes.list_all("session-1")
        assert len(committed) == 1
        assert committed[0].session_sequence == 1
        assert committed[0].status.value == "adopted"

        replay = harness.commit_session_changes(request)
        assert replay.committed
        assert len(envelopes.list_all("session-1")) == 1

        parent_state = runtime.inspect("parent-task")
        second = harness.commit_session_changes(SessionCommitRequest(
            request_id="commit-request-2",
            session_id="session-1",
            task_updates=(SessionTaskUpdate(
                task_id="parent-task",
                expected_sequence=parent_state.sequence,
                event_type="session_workflow_progress",
                payload={"completed_nodes": [
                    "repair-worker", "verify-worker"]},
            ),),
        ))
        assert second.committed
        ordered = envelopes.list_all("session-1")
        assert [item.session_sequence for item in ordered] == [1, 2]
        assert all(item.status.value == "adopted" for item in ordered)

    asyncio.run(scenario())


def test_session_commit_resumes_after_crash_and_replays_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        state_path = tmp_path / "runtime" / "tasks.json"
        runtime = LocalTaskRuntime(state_path=state_path)
        parent = runtime.submit(
            _task("parent-task"), ImmediateExecutor())
        child = runtime.submit(
            _task("child-task", parent_task_id="parent-task"),
            ImmediateExecutor(),
        )
        await parent.wait()
        await child.wait()
        request = _request(runtime)

        documents = _document_store(
            tmp_path / "runtime" / "documents.json")
        journal = LocalDurableCommitStore(
            tmp_path / "runtime" / "commits.json")
        service = SessionCommitService(
            DurableCrossStoreCommitCoordinator(journal),
            documents,
            runtime,
            LocalSessionCommitStore(
                tmp_path / "runtime" / "session-commits.json"),
        )
        original = runtime.record_event
        notifications = RecordingNotificationSink()
        runtime.notification_sink = notifications

        def crash_on_parent(
            task_id: str,
            payload,
            *,
            event_type: str = "",
            event_id: str = "",
            publish_notification: bool = True,
            increment_state_sequence: bool = True,
        ):
            if task_id == "parent-task":
                raise SimulatedCrash("crash before parent progress")
            return original(
                task_id,
                payload,
                event_type=event_type,
                event_id=event_id,
                publish_notification=publish_notification,
                increment_state_sequence=increment_state_sequence,
            )

        monkeypatch.setattr(runtime, "record_event", crash_on_parent)
        with pytest.raises(SimulatedCrash):
            service.commit(request)
        monkeypatch.setattr(runtime, "record_event", original)

        pending = journal.list_pending()
        assert len(pending) == 1
        assert pending[0].completed_components == (
            "business_document",
            "task:child-task",
        )
        assert not any(
            getattr(item, "event_type", "") == "session_node_completed"
            for item in notifications.notifications
        )
        assert _count_events(
            runtime, "child-task", request.task_updates[0].event_id) == 1

        restarted = LocalTaskRuntime(state_path=state_path)
        restarted_documents = _document_store(
            tmp_path / "runtime" / "documents.json")
        restarted_journal = LocalDurableCommitStore(
            tmp_path / "runtime" / "commits.json")
        adopted_notifications = RecordingNotificationSink()
        restarted.notification_sink = adopted_notifications
        harness = _agent_runtime(
            tmp_path,
            restarted,
            restarted_documents,
            SessionCommitService(
                DurableCrossStoreCommitCoordinator(restarted_journal),
                restarted_documents,
                restarted,
                LocalSessionCommitStore(
                    tmp_path / "runtime" / "session-commits.json"),
            ),
        )
        recovered_ids = harness.recover_pending_commits()

        assert len(recovered_ids) == 1
        assert restarted_documents.get("repair-1").generation == 1  # type: ignore[union-attr]
        assert _count_events(
            restarted, "child-task", request.task_updates[0].event_id) == 1
        assert _count_events(
            restarted, "parent-task", request.task_updates[1].event_id) == 1
        assert restarted_journal.list_all()[0].status is (
            DurableCommitStatus.COMMITTED)
        assert {
            getattr(item, "task_id", "")
            for item in adopted_notifications.notifications
            if getattr(item, "event_type", "") == "task_state_adopted"
        } == {"child-task", "parent-task"}

    asyncio.run(scenario())


def test_session_commit_rejects_stale_task_revision_before_any_write(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(
            state_path=tmp_path / "runtime" / "tasks.json")
        parent = runtime.submit(
            _task("parent-task"), ImmediateExecutor())
        child = runtime.submit(
            _task("child-task", parent_task_id="parent-task"),
            ImmediateExecutor(),
        )
        await parent.wait()
        await child.wait()
        documents = _document_store(
            tmp_path / "runtime" / "documents.json")
        journal = LocalDurableCommitStore(
            tmp_path / "runtime" / "commits.json")
        harness = _agent_runtime(
            tmp_path,
            runtime,
            documents,
            SessionCommitService(
                DurableCrossStoreCommitCoordinator(journal),
                documents,
                runtime,
                LocalSessionCommitStore(
                    tmp_path / "runtime" / "session-commits.json"),
            ),
        )
        request = _request(runtime)
        stale_child = replace(
            request.task_updates[0],
            expected_sequence=request.task_updates[0].expected_sequence + 1,
        )

        result = harness.commit_session_changes(replace(
            request,
            task_updates=(stale_child, request.task_updates[1]),
        ))

        assert not result.committed
        assert result.metadata["status"] == "needs_attention"
        assert documents.get("repair-1").generation == 0  # type: ignore[union-attr]
        assert _count_events(
            runtime, "child-task", stale_child.event_id) == 0

    asyncio.run(scenario())


def _count_events(
    runtime: LocalTaskRuntime,
    task_id: str,
    event_id: str,
) -> int:
    return sum(
        1 for event in runtime.read_events(task_id)
        if event.get("event_id") == event_id
    )


def test_session_envelope_sequence_and_frozen_request(tmp_path: Path) -> None:
    store = LocalSessionCommitStore(tmp_path / "session-commits.json")
    first = SessionCommitRequest(
        request_id="request-1",
        session_id="session-1",
        task_updates=(SessionTaskUpdate(
            task_id="task-1",
            expected_sequence=3,
        ),),
    )
    with store.locked("session-1"):
        prepared = store.prepare(first)
        replayed = store.prepare(first)
        assert replayed.envelope_id == prepared.envelope_id
        assert replayed.session_sequence == 1
        with pytest.raises(SessionCommitRequestConflict):
            store.prepare(replace(
                first,
                task_updates=(
                    replace(first.task_updates[0], expected_sequence=4),
                ),
            ))

    second = SessionCommitRequest(
        request_id="request-2",
        session_id="session-1",
        task_updates=(SessionTaskUpdate(
            task_id="task-1",
            expected_sequence=4,
        ),),
    )
    with store.locked("session-1"):
        prepared_second = store.prepare(second)
    restored = LocalSessionCommitStore(tmp_path / "session-commits.json")
    assert [
        item.session_sequence for item in restored.list_all("session-1")
    ] == [1, 2]
    assert prepared_second.session_sequence == 2


def test_session_task_update_normalizes_and_roundtrips_side_effect_ids() -> None:
    update = SessionTaskUpdate(
        task_id="parent-task",
        expected_sequence=3,
        side_effect_ids=("effect-1", "effect-1", " "),
    )
    assert update.side_effect_ids == ("effect-1",)
    restored = SessionTaskUpdate.from_dict(update.to_dict())
    assert restored.side_effect_ids == ("effect-1",)
    assert SessionTaskUpdate(
        task_id="parent-task", expected_sequence=3).side_effect_ids == ()


def test_session_commit_records_side_effect_ids_in_task_event(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = LocalTaskRuntime(
            state_path=tmp_path / "runtime" / "tasks.json")
        parent = runtime.submit(
            _task("parent-task"), ImmediateExecutor())
        await parent.wait()
        documents = _document_store(
            tmp_path / "runtime" / "documents.json")
        journal = LocalDurableCommitStore(
            tmp_path / "runtime" / "commits.json")
        envelopes = LocalSessionCommitStore(
            tmp_path / "runtime" / "session-commits.json")
        harness = _agent_runtime(
            tmp_path,
            runtime,
            documents,
            SessionCommitService(
                DurableCrossStoreCommitCoordinator(journal),
                documents,
                runtime,
                envelopes,
            ),
        )
        state = runtime.inspect("parent-task")
        request = SessionCommitRequest(
            request_id="commit-effects-1",
            session_id="session-1",
            task_updates=(SessionTaskUpdate(
                task_id="parent-task",
                expected_sequence=state.sequence,
                side_effect_ids=("effect-a", "effect-b"),
            ),),
        )
        result = harness.commit_session_changes(request)
        assert result.committed
        commit_event = next(
            event for event in runtime.read_events("parent-task")
            if event.get("event_id") == "commit-effects-1:task:parent-task")
        assert commit_event["payload"]["side_effect_ids"] == [
            "effect-a", "effect-b"]

    asyncio.run(scenario())


def test_session_task_update_roundtrips_plan_control() -> None:
    control = {"mode": "todo", "nodes": [{"id": "a", "objective": "A"}]}
    update = SessionTaskUpdate(
        task_id="parent-task",
        expected_sequence=1,
        plan_control=control,
    )
    assert update.plan_control == control
    restored = SessionTaskUpdate.from_dict(update.to_dict())
    assert restored.plan_control == control
