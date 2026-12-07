"""MCP 后台任务的观察者：失败必须可见（US5）。

为什么要单独成模块：``mcp/client.py`` 接近 800 行上限，而"spawn 之后必须
观察结果"是一条独立不变量——裸 ``create_task`` 的异常会被 GC 丢弃，
server 侧请求于是永远等不到应答。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, List, Optional, Set

__all__ = ["BackgroundTaskRunner"]


class BackgroundTaskRunner:
    """串行登记后台任务，超时或异常都落成可见事实。"""

    def __init__(
        self,
        *,
        owner: str,
        log: Optional[Callable[[str], None]] = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.owner = str(owner or "")
        self._log = log or (lambda _message: None)
        self.timeout_seconds = float(timeout_seconds or 0.0)
        self._tasks: Set["asyncio.Task[None]"] = set()
        self._failures: List[str] = []

    # -- projection --------------------------------------------------------
    @property
    def failures(self) -> tuple[str, ...]:
        return tuple(self._failures)

    def pending(self) -> int:
        return len(self._tasks)

    async def quiesce(self, timeout: float = 5.0) -> None:
        """等待所有后台任务结束（测试与关停路径用）。"""
        tasks = [task for task in self._tasks if not task.done()]
        if not tasks:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
        except asyncio.TimeoutError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    # -- scheduling --------------------------------------------------------
    def spawn(self, coro: Any, *, label: str) -> Optional["asyncio.Task[None]"]:
        try:
            task = asyncio.get_running_loop().create_task(
                self._bounded(coro, label))
        except RuntimeError:
            closer = getattr(coro, "close", None)
            if callable(closer):
                closer()
            return None
        self._tasks.add(task)
        task.add_done_callback(self._done)
        return task

    async def _bounded(self, coro: Any, label: str) -> None:
        if self.timeout_seconds <= 0:
            await coro
            return
        try:
            await asyncio.wait_for(coro, timeout=self.timeout_seconds)
        except asyncio.TimeoutError as exc:
            # asyncio.TimeoutError 的 str 为空，必须自己补上"超了什么、多久"。
            raise TimeoutError(
                f"{label} 超时 {self.timeout_seconds}s") from exc

    def _done(self, task: "asyncio.Task[None]") -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            return
        message = (
            f"MCP 后台任务失败[{self.owner}]: "
            f"{type(error).__name__}: {error}"
        )[:500]
        self._failures.append(message)
        self._log(message)
