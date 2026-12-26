"""Event/state commit, integrity and recovery bundle tests."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.runtime_state import (
    RuntimeCheckpointRef,
    RuntimeTaskStatus,
    RuntimeTaskTransitionError,
    validate_task_status_transition,
)
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort
from krelcode.contracts.task_lifecycle import (
    RuntimeStateCommit,
    TaskEventRetentionPolicy,
    TaskEventSnapshot,
)
from krelcode.scheduling.runtime.execution import LocalTaskRuntime
from krelcode.scheduling.runtime.execution.task_events import LocalTaskEventJournal
from krelcode.scheduling.runtime.execution.task_state_store import RuntimeStateStoreCorrupted
from krelcode.scheduling.runtime.state_consistency import LocalCrossStoreCommitCoordinator
from krelcode.state.storage.recovery_bundle_store import LocalTaskRecoveryBundleStore
from krelcode.state.storage.state_pointer_store import LocalStatePointerStore


def _task(task_id: str) -> RuntimeTask:
    return RuntimeTask(
        task_id=task_id,
        turn_id=f"turn-{task_id}",
        message="inspect runtime",
        application=ApplicationRequestFactory.from_input_source(
            "headless",
            goal="inspect runtime",
        ),
    )


class _ImmediateExecutor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        await asyncio.sleep(0)
        return f"done:{task.task_id}"


class _BlockingExecutor(RuntimeTaskExecutorPort):
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def execute(self, task: RuntimeTask) -> str:
        self.started.set()
        await asyncio.sleep(30)
        return "never"


def test_record_event_commits_state_and_pointer_idempotently(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        state_path = tmp_path / "tasks.json"
        pointer_path = tmp_path / "pointers.json"
        runtime = LocalTaskRuntime(
            state_path=state_path,
            state_pointer_store=LocalStatePointerStore(pointer_path),
            commit_coordinator=LocalCrossStoreCommitCoordinator(),
        )
        handle = runtime.submit(_task("commit-event"), _ImmediateExecutor())
        await handle.wait()
        before = runtime.inspect(handle.task_id)

        cursor = runtime.record_event(
            handle.task_id,
            {"fact": "committed"},
            event_type="business_fact",
            event_id="event-fixed-1",
        )
        after = runtime.inspect(handle.task_id)
        pointer = LocalStatePointerStore(pointer_path).get(handle.task_id)
        assert cursor.event_id == "event-fixed-1"
        assert after.sequence == before.sequence + 1
        assert after.event_cursor == cursor
        assert pointer is not None
        assert pointer.event_id == cursor.event_id
        assert pointer.event_digest == cursor.digest
        assert pointer.state_sequence == after.sequence

        duplicate = runtime.record_event(
            handle.task_id,
            {"fact": "ignored duplicate"},
            event_type="business_fact",
            event_id="event-fixed-1",
        )
        assert duplicate == cursor
        assert runtime.inspect(handle.task_id).sequence == after.sequence
        records = runtime.read_events(handle.task_id)
        matching = [
            item for item in records
            if item.get("event_id") == "event-fixed-1"
        ]
        assert len(matching) == 1
        payload = matching[0]["payload"]
        assert isinstance(payload, dict)
        assert payload["_runtime_commit"]["event_id"] == "event-fixed-1"
        assert any(
            item.get("event_type") == "task_state_transition"
            for item in records
        )
        await runtime.close()

        restored = LocalTaskRuntime(
            state_path=state_path,
            state_pointer_store=LocalStatePointerStore(pointer_path),
        )
        loaded = restored.inspect(handle.task_id)
        assert loaded.status is RuntimeTaskStatus.COMPLETED
        assert loaded.event_cursor == cursor
        assert restored.verify_events(handle.task_id).valid

    asyncio.run(scenario())


def test_unprojected_event_is_replayed_before_recovery(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        state_path = tmp_path / "source" / "tasks.json"
        runtime = LocalTaskRuntime(state_path=state_path)
        handle = runtime.submit(_task("projection"), _ImmediateExecutor())
        await handle.wait()
        before = runtime.inspect(handle.task_id)
        journal = LocalTaskEventJournal(
            state_path.with_name(state_path.name + ".events.jsonl"))
        commit = RuntimeStateCommit(
            commit_id="commit-unprojected",
            task_id=handle.task_id,
            expected_state_sequence=before.sequence,
            resulting_state_sequence=before.sequence + 1,
            event_id="event-unprojected",
            event_sequence=before.event_cursor.sequence + 1,
            state_patch={"status": RuntimeTaskStatus.COMPLETED.value},
        )
        cursor = journal.append(
            handle.task_id,
            {
                "type": "business_fact",
                "_runtime_commit": commit.to_dict(),
            },
            event_type="business_fact",
            event_id=commit.event_id,
        )
        await runtime.close()

        target_dir = tmp_path / "restart"
        target_dir.mkdir()
        target_state = target_dir / "tasks.json"
        target_journal = target_dir / "tasks.json.events.jsonl"
        shutil.copy2(state_path, target_state)
        shutil.copy2(
            state_path.with_name(state_path.name + ".events.jsonl"),
            target_journal,
        )
        restarted = LocalTaskRuntime(state_path=target_state)
        projected = restarted.inspect(handle.task_id)
        assert projected.status is RuntimeTaskStatus.COMPLETED
        assert projected.sequence == before.sequence + 1
        assert projected.event_cursor == cursor
        assert restarted.verify_events(handle.task_id).valid

    asyncio.run(scenario())


def test_event_log_corruption_quarantines_task(tmp_path: Path) -> None:
    async def scenario() -> None:
        state_path = tmp_path / "source" / "tasks.json"
        runtime = LocalTaskRuntime(state_path=state_path)
        handle = runtime.submit(_task("corrupt-event"), _ImmediateExecutor())
        await handle.wait()
        await runtime.close()

        target_dir = tmp_path / "restart"
        target_dir.mkdir()
        target_state = target_dir / "tasks.json"
        target_journal = target_dir / "tasks.json.events.jsonl"
        shutil.copy2(state_path, target_state)
        shutil.copy2(
            state_path.with_name(state_path.name + ".events.jsonl"),
            target_journal,
        )
        with target_journal.open("a", encoding="utf-8") as handle_file:
            handle_file.write("{truncated")
        restarted = LocalTaskRuntime(state_path=target_state)
        state = restarted.inspect(handle.task_id)
        assert state.status is RuntimeTaskStatus.WAITING_STORAGE
        assert state.error_info is not None
        assert "event_log" in state.error_info.message

    asyncio.run(scenario())


def test_corrupt_task_state_store_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "tasks.json"
    path.write_text("{invalid", encoding="utf-8")
    with pytest.raises(RuntimeStateStoreCorrupted):
        LocalTaskRuntime(state_path=path)


def test_event_compaction_creates_replay_snapshot(tmp_path: Path) -> None:
    journal = LocalTaskEventJournal(tmp_path / "events.jsonl")
    for _ in range(5):
        journal.append("task-1", {}, event_type="heartbeat")
    journal.append("task-1", {}, event_type="task_state_transition")
    for _ in range(3):
        journal.append("task-1", {}, event_type="task_ready_stage")
    latest = journal.cursor("task-1")
    assert journal.verify("task-1", expected_cursor=latest).valid

    result = journal.compact(
        "task-1",
        TaskEventRetentionPolicy(retain_last=2),
    )
    assert result.removed_events == 5
    assert result.snapshot.through_sequence == 5
    assert journal.verify("task-1", expected_cursor=latest).valid
    replay = journal.read("task-1", after_sequence=0)
    assert replay[0]["event_type"] == "event_snapshot"
    assert replay[0]["sequence"] == 5


def test_event_snapshot_before_log_rewrite_is_idempotent(
    tmp_path: Path,
) -> None:
    path = tmp_path / "events.jsonl"
    journal = LocalTaskEventJournal(path)
    first = journal.append("task-1", {}, event_type="heartbeat")
    journal.append("task-1", {}, event_type="heartbeat")
    third = journal.append("task-1", {}, event_type="heartbeat")
    journal._write_snapshot(TaskEventSnapshot(
        snapshot_id="snapshot-before-rewrite",
        task_id="task-1",
        through_sequence=first.sequence,
        through_event_id=first.event_id,
        through_digest=first.digest,
        event_ids=(first.event_id,),
    ))

    restarted = LocalTaskEventJournal(path)
    assert restarted.verify(
        "task-1",
        expected_cursor=third,
    ).valid
    replay = restarted.read("task-1", after_sequence=0)
    assert [item["sequence"] for item in replay] == [1, 2, 3]
    assert replay[0]["event_type"] == "event_snapshot"
    assert journal.cursor("task-1").sequence == third.sequence


def test_recovery_bundle_is_immutable_and_linked_to_checkpoint(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store = LocalTaskRecoveryBundleStore(tmp_path / "bundles")
        runtime = LocalTaskRuntime(recovery_bundle_store=store)
        executor = _BlockingExecutor()
        handle = runtime.submit(_task("bundle"), executor)
        await executor.started.wait()
        checkpoint = RuntimeCheckpointRef(
            checkpoint_id="checkpoint-1",
            kind="context",
            task_id=handle.task_id,
            safe_to_resume=True,
        )
        runtime.record_checkpoint(handle.task_id, checkpoint)
        state = runtime.inspect(handle.task_id)
        assert state.checkpoint is not None
        bundle_id = state.checkpoint.metadata["recovery_bundle_id"]
        bundle = store.load(str(bundle_id))
        assert bundle is not None
        assert bundle.checkpoint_id == "checkpoint-1"
        assert bundle.event_cursor.sequence <= state.event_cursor.sequence
        assert bundle.state_payload["task_id"] == handle.task_id
        await runtime.cancel(handle.task_id)

    asyncio.run(scenario())


def test_invalid_task_transition_is_rejected() -> None:
    with pytest.raises(RuntimeTaskTransitionError):
        validate_task_status_transition(
            RuntimeTaskStatus.COMPLETED,
            RuntimeTaskStatus.RUNNING,
        )


# -- 任务事件日志：read 不许每次重解析整个文件 ---------------------------------------------------
#
# `read()` 曾无条件 `_read_file()`（整文件 JSON 解析）。一次 turn 里 read 会被调用多次
# （continuation 抓取、状态投影、UI 轮询）且文件同时在增长 → O(n²)，实测 5 次 read 4.3s。
# 现在解析结果按记录缓存，本进程 append 直接并入缓存。

def test_read_reuses_parsed_records(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "events.jsonl"
    journal = LocalTaskEventJournal(path)
    for index in range(3):
        journal.append("task-1", {"index": index}, event_type="step")

    calls: list[int] = []
    original = journal._read_file

    def counting() -> list[dict[str, object]]:
        calls.append(1)
        return original()

    monkeypatch.setattr(journal, "_read_file", counting)
    assert len(journal.read("task-1")) == 3
    assert len(journal.read("task-1")) == 3
    assert calls == []                    # 没有变化 → 完全不读文件



def test_verify_reuses_parsed_records_and_detects_corruption(
    tmp_path: Path, monkeypatch
) -> None:
    path = tmp_path / "events.jsonl"
    journal = LocalTaskEventJournal(path)
    journal.append("task-1", {"index": 0}, event_type="step")
    journal.append("task-1", {"index": 1}, event_type="step")

    calls: list[int] = []
    original = journal._read_file_strict

    def counting() -> tuple[list[dict[str, object]], str]:
        calls.append(1)
        return original()

    monkeypatch.setattr(journal, "_read_file_strict", counting)
    assert journal.verify("task-1").valid
    assert journal.verify("task-1").valid
    assert calls == []                    # 文件未变 → 不重读整份日志

    with path.open("a", encoding="utf-8") as handle:
        handle.write("{broken\n")
    assert not journal.verify("task-1").valid
    assert calls == [1]

def test_own_append_does_not_trigger_a_reload(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "events.jsonl"
    journal = LocalTaskEventJournal(path)
    journal.append("task-1", {"index": 0}, event_type="step")
    journal.read("task-1")

    calls: list[int] = []
    monkeypatch.setattr(
        journal, "_reload", lambda: calls.append(1))

    journal.append("task-1", {"index": 1}, event_type="step")

    assert calls == []
    assert [item["sequence"] for item in journal.read("task-1")] == [1, 2]


def test_external_appends_are_picked_up(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    writer = LocalTaskEventJournal(path)
    reader = LocalTaskEventJournal(path)

    writer.append("task-1", {"index": 0}, event_type="step")
    assert len(reader.read("task-1")) == 1

    writer.append("task-1", {"index": 1}, event_type="step")
    records = reader.read("task-1")

    assert len(records) == 2
    assert [item["sequence"] for item in records] == [1, 2]


def test_directory_fsync_only_on_file_creation(tmp_path: Path, monkeypatch) -> None:
    """目录项只在文件创建时变化；后续 append 只需 fsync 文件本身。

    之前每条任务事件都 fsync 目录：一次 turn ~65 次多余的目录同步。
    """
    import krelcode.scheduling.runtime.execution.task_events as module

    calls: list[Path] = []
    monkeypatch.setattr(
        module, "fsync_directory", lambda path: calls.append(path))

    journal = LocalTaskEventJournal(tmp_path / "events.jsonl")
    journal.append("task-1", {"index": 0}, event_type="step")
    assert len(calls) == 1                 # 首次创建：目录必须持久化

    for index in range(1, 5):
        journal.append("task-1", {"index": index}, event_type="step")
    assert len(calls) == 1                 # 后续 append 不再同步目录
