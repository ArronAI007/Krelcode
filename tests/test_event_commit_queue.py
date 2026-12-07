"""落盘提交队列：保序、栅栏、失败可见（quickstart.md §3）。

对应 spec FR-008、SC-008（延迟解耦）与 VR-8/VR-9（保序、fail-closed）。
"""

from __future__ import annotations

import asyncio
import time
from typing import List, Tuple

import pytest

from krelcode.runtime.execution.task_event_commit import (
    JournalWriteError,
    TaskEventCommitter,
)


def test_journal_sequence_monotonic_under_concurrency() -> None:
    writes: List[Tuple[str, str]] = []

    def writer(task_id: str, payload: object, event_type: str) -> None:
        writes.append((task_id, event_type))

    async def run() -> Tuple[List[Tuple[str, str]], int]:
        committer = TaskEventCommitter(writer=writer)  # type: ignore[arg-type]
        for index in range(50):
            committer.submit("t1", {"i": index}, event_type=f"e{index}")
            if index % 7 == 0:
                await asyncio.sleep(0)
        await committer.flush()
        await committer.aclose()
        return writes, committer.committed

    writes, committed = asyncio.run(run())
    assert committed == 50
    assert [event for _task, event in writes] == [
        f"e{index}" for index in range(50)], "落盘顺序必须等于提交顺序"


def test_flush_barrier_makes_terminal_visible() -> None:
    seen: List[str] = []

    def slow_writer(task_id: str, payload: object, event_type: str) -> None:
        time.sleep(0.01)
        seen.append(event_type)

    async def run() -> None:
        committer = TaskEventCommitter(
            writer=slow_writer, flush_timeout_seconds=2.0)  # type: ignore[arg-type]
        committer.submit("t1", {}, event_type="RunFinished")
        assert seen == [], "flush 之前不应假设已落盘"
        await committer.flush()
        assert seen == ["RunFinished"]
        await committer.aclose()

    asyncio.run(run())


def test_write_failure_fails_closed() -> None:
    def broken_writer(task_id: str, payload: object, event_type: str) -> None:
        raise OSError("disk full")

    async def run() -> None:
        committer = TaskEventCommitter(writer=broken_writer)  # type: ignore[arg-type]
        committer.submit("t1", {}, event_type="RunFinished")
        with pytest.raises(JournalWriteError, match="disk full"):
            await committer.flush()
        failure = committer.failure
        assert failure is not None and failure.error_type == "OSError"
        await committer.aclose()

    asyncio.run(run())


def test_emit_latency_decoupled_from_disk() -> None:
    def slow_writer(task_id: str, payload: object, event_type: str) -> None:
        time.sleep(0.1)

    async def run() -> float:
        committer = TaskEventCommitter(writer=slow_writer)  # type: ignore[arg-type]
        started = time.monotonic()
        for _ in range(5):
            committer.submit("t1", {}, event_type="StepStarted")
        elapsed = (time.monotonic() - started) * 1000
        await committer.flush()
        await committer.aclose()
        return elapsed

    submit_ms = asyncio.run(run())
    assert submit_ms < 50, f"提交路径不应等待磁盘：{submit_ms:.1f}ms"


def test_queue_overflow_is_visible_not_silent() -> None:
    def writer(task_id: str, payload: object, event_type: str) -> None:
        time.sleep(0.01)

    async def run() -> None:
        committer = TaskEventCommitter(writer=writer, max_pending=2)  # type: ignore[arg-type]
        with pytest.raises(JournalWriteError, match="队列已满"):
            for index in range(10):
                committer.submit("t1", {"i": index}, event_type="StepStarted")
        await committer.aclose()

    asyncio.run(run())
