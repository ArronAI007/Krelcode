"""Cooperative tool-abort signal.

A tool needs a *cancellation primitive*, not a data contract: it owns an
``asyncio.Event``, is awaited by tool runtimes and is reset between turns.
That is execution semantics, so it lives in ``core``; ``contracts.tool`` keeps
re-exporting it so the public contract surface is unchanged.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Optional


class ActionInterrupted(Exception):
    """Cooperative interruption of one Action without cancelling its Task."""

    def __init__(self, reason: str = "用户中断当前 Action") -> None:
        super().__init__(reason)
        self.reason = str(reason or "用户中断当前 Action")


@dataclass
class TurnAbortSignal:
    """工具可见的协作式中止信号；Task.cancel 仍负责强制中断。"""

    _event: Optional[asyncio.Event] = field(default=None, repr=False)
    reason: str = ""
    action_only: bool = False

    def __post_init__(self) -> None:
        if self._event is None:
            self._event = asyncio.Event()

    @property
    def is_cancelled(self) -> bool:
        return bool(self._event is not None and self._event.is_set())

    def cancel(self, reason: str = "用户中止", *, action_only: bool = False) -> None:
        self.reason = reason
        self.action_only = bool(action_only)
        if self._event is None:
            self._event = asyncio.Event()
        self._event.set()

    def reset(self) -> None:
        self.reason = ""
        self.action_only = False
        if self._event is not None:
            self._event.clear()

    def check(self) -> None:
        if self.is_cancelled:
            if self.action_only:
                raise ActionInterrupted(self.reason)
            raise asyncio.CancelledError(self.reason or "任务已中止")

    async def wait(self) -> None:
        if self._event is None:
            self._event = asyncio.Event()
        await self._event.wait()


__all__ = ["ActionInterrupted", "TurnAbortSignal"]
