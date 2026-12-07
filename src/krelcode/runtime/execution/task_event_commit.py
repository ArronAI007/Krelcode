"""有序单写者 + ``flush`` 栅栏的事件落盘提交队列。

为什么需要：``TaskStateControl.record_event`` 过去在 ``EventBus.emit`` 的热路径上
同步写事件与状态指针，磁盘抖动会以线性方式折算进模型流首 token 时延。把落盘
挪到单一写者协程里，既保住"序号单调、顺序即因果"，又让调用方只在**必须持久**
的检查点（turn 终态、审批、副作用前后）显式 ``flush``。

不变量（见 ``specs/003-harness-flow-audit/data-model.md`` §9 VR-8/VR-9）：

1. 单写者串行：提交顺序 = 落盘顺序，禁止并发写；
2. ``flush`` 之后，之前提交的记录必须可读；
3. 写失败 **fail-closed**：``flush`` 抛 ``JournalWriteError``，不允许"日志失败但继续跑"。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Callable, List, Mapping, Optional, Tuple

__all__ = [
    "CommitFailure",
    "JournalWriteError",
    "TaskEventCommitter",
    "attach_event_committer",
    "defer_or_persist",
    "flush_journal",
]

Writer = Callable[[str, Mapping[str, object], str], object]


class JournalWriteError(RuntimeError):
    """落盘失败：调用方必须把它当作本轮失败，而不是继续推进。"""


@dataclass
class CommitFailure:
    task_id: str
    event_type: str
    error_type: str
    message: str
    at: float


@dataclass
class _Pending:
    task_id: str
    payload: Mapping[str, object]
    event_type: str
    future: "asyncio.Future[None]"
    writer: Optional[Writer] = None


@dataclass
class TaskEventCommitter:
    """把事件写入排进单一协作者，并暴露 ``flush`` 栅栏。"""

    writer: Writer
    flush_timeout_seconds: float = 5.0
    max_pending: int = 4096
    clock: Callable[[], float] = time.monotonic
    _queue: Optional["asyncio.Queue[_Pending]"] = field(default=None, init=False)
    _worker: Optional["asyncio.Task[None]"] = field(default=None, init=False)
    _failure: Optional[CommitFailure] = field(default=None, init=False)
    _submitted: int = field(default=0, init=False)
    _committed: int = field(default=0, init=False)
    _failures: List[CommitFailure] = field(default_factory=list, init=False)

    # -- lifecycle ---------------------------------------------------------
    def attach(self) -> None:
        """在当前事件循环里启动写者（幂等）。"""
        if self._worker is not None and not self._worker.done():
            return
        self._queue = asyncio.Queue(maxsize=max(1, int(self.max_pending)))
        self._worker = asyncio.get_running_loop().create_task(self._run())

    async def aclose(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None

    # -- submission --------------------------------------------------------
    def submit(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
        writer: Optional[Writer] = None,
    ) -> "asyncio.Future[None]":
        """把一次写入排进队列。

        必须已有运行中的事件循环（生产路径由 turn 驱动）；没有循环时调用方应
        退回同步写，而不是假装已落盘。
        """
        self.attach()
        assert self._queue is not None
        future: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        pending = _Pending(
            task_id=str(task_id or ""),
            payload=payload,
            event_type=str(event_type or ""),
            future=future,
            writer=writer,
        )
        try:
            self._queue.put_nowait(pending)
        except asyncio.QueueFull as exc:
            raise JournalWriteError(
                "事件落盘队列已满：拒绝静默丢弃审计记录") from exc
        self._submitted += 1
        return future

    async def flush(self, timeout: Optional[float] = None) -> int:
        """等待此前提交的全部写入落盘；失败或超时抛 ``JournalWriteError``。"""
        if self._failure is not None:
            raise JournalWriteError(self._failure.message)
        if self._queue is None or self._queue.empty():
            return self._committed
        budget = (
            self.flush_timeout_seconds if timeout is None else float(timeout))
        marker = self.submit("__flush__", {}, event_type="__flush__")
        try:
            if budget > 0:
                await asyncio.wait_for(asyncio.shield(marker), timeout=budget)
            else:
                await marker
        except asyncio.TimeoutError as exc:
            raise JournalWriteError(
                f"事件落盘 flush 超时 {budget}s；剩余 "
                f"{self.pending()} 条") from exc
        if self._failure is not None:
            raise JournalWriteError(self._failure.message)
        return self._committed

    # -- projection --------------------------------------------------------
    def pending(self) -> int:
        return max(0, self._submitted - self._committed - (1 if self._failure else 0))

    @property
    def submitted(self) -> int:
        return self._submitted

    @property
    def committed(self) -> int:
        return self._committed

    @property
    def failure(self) -> Optional[CommitFailure]:
        return self._failure

    def failures(self) -> Tuple[CommitFailure, ...]:
        return tuple(self._failures)

    # -- writer ------------------------------------------------------------
    async def _run(self) -> None:
        assert self._queue is not None
        while True:
            pending = await self._queue.get()
            if pending.event_type == "__flush__":
                if not pending.future.done():
                    pending.future.set_result(None)
                continue
            try:
                (pending.writer or self.writer)(
                    pending.task_id, pending.payload, pending.event_type)
            except Exception as exc:  # noqa: BLE001 - 必须转成可见失败
                failure = CommitFailure(
                    task_id=pending.task_id,
                    event_type=pending.event_type,
                    error_type=type(exc).__name__,
                    message=f"{type(exc).__name__}: {exc}"[:500],
                    at=self.clock(),
                )
                self._failure = failure
                self._failures.append(failure)
                if not pending.future.done():
                    pending.future.set_exception(JournalWriteError(
                        failure.message))
                # 失败后继续服务 flush 标记，但不再消费真实写入。
                continue
            self._committed += 1
            if not pending.future.done():
                pending.future.set_result(None)


def attach_event_committer(
    owner: object,
    *,
    flush_timeout_seconds: float = 5.0,
) -> TaskEventCommitter:
    """给运行时挂上批量落盘提交者（幂等；重复调用返回同一个）。"""

    existing = getattr(owner, "event_committer", None)
    if isinstance(existing, TaskEventCommitter):
        return existing
    persist = getattr(owner, "_persist_with_pointer", None)

    def _writer(task_id: str, _payload: Mapping[str, object], _kind: str) -> None:
        if callable(persist):
            persist(task_id)

    committer = TaskEventCommitter(
        writer=_writer,
        flush_timeout_seconds=flush_timeout_seconds,
    )
    setattr(owner, "event_committer", committer)
    return committer


def _inline_writer(owner: object, task_id: str, cursor: object) -> bool:
    """同步写回退路径（未挂提交者 / 无运行循环 / 队列满）。"""

    if cursor is not None:
        persist = getattr(owner, "_persist", None)
        sync = getattr(owner, "_sync_state_pointer", None)
        if not callable(persist):
            return False
        written = bool(persist())
        if written and callable(sync):
            sync(task_id, cursor)
        return written
    persist_with_pointer = getattr(owner, "_persist_with_pointer", None)
    if not callable(persist_with_pointer):
        return False
    return bool(persist_with_pointer(task_id))


def defer_or_persist(
    owner: object,
    task_id: str,
    *,
    cursor: object = None,
    force: bool = False,
) -> bool:
    """事件已进 journal 后，把"状态 + 指针"持久化挪到单写者。

    没有挂载提交者（SDK/测试/未启用）或没有运行中的循环时退回同步写，
    行为与改动前完全一致——接线可以从生产装配逐步开启。
    """
    committer = getattr(owner, "event_committer", None)
    if not isinstance(committer, TaskEventCommitter):
        return _inline_writer(owner, task_id, cursor)

    def _write(tid: str, _payload: object, _kind: str) -> None:
        _inline_writer(owner, tid, cursor)

    try:
        committer.submit(
            task_id, {}, event_type="state_persist", writer=_write)
    except (RuntimeError, JournalWriteError):
        # 没有运行中的循环 / 队列已满：宁可同步写，也不静默丢持久化。
        return _inline_writer(owner, task_id, cursor)
    return True


async def flush_journal(owner: object, timeout: Optional[float] = None) -> int:
    """等待挂在该宿主上的提交队列落盘（终态/审批/副作用前必调）。"""
    committer = getattr(owner, "event_committer", None)
    flush = getattr(committer, "flush", None)
    if not callable(flush):
        return 0
    return int(await flush(timeout))
