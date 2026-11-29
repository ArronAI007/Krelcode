"""Background idle Environment reaper."""

from __future__ import annotations

import asyncio
from typing import Callable, Optional

from .pool import EnvironmentPool


class EnvironmentIdleReaper:
    def __init__(
        self,
        pool: EnvironmentPool,
        *,
        interval_seconds: float = 30.0,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.pool = pool
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.log = log or (lambda _text: None)
        self._task: Optional[asyncio.Task[None]] = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(
            self._run(), name="environment-idle-reaper")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def run_once(self) -> tuple[str, ...]:
        disposed = await self.pool.reap_idle()
        for environment_id in disposed:
            self.log(
                f"[environment] idle reaped: {environment_id}")
        return disposed

    async def _run(self) -> None:
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(
                    f"[environment] idle reaper failed: "
                    f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(self.interval_seconds)


__all__ = ["EnvironmentIdleReaper"]
