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
        snapshot_max_age_seconds: Optional[float] = None,
        keep_latest_snapshots: int = 1,
    ) -> None:
        self.pool = pool
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.log = log or (lambda _text: None)
        self.snapshot_max_age_seconds = (
            max(0.0, float(snapshot_max_age_seconds))
            if snapshot_max_age_seconds is not None else None
        )
        self.keep_latest_snapshots = max(0, int(keep_latest_snapshots))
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
        snapshots = (
            await self.pool.gc_snapshots(
                max_age_seconds=self.snapshot_max_age_seconds,
                keep_latest_per_environment=self.keep_latest_snapshots,
            )
            if self.snapshot_max_age_seconds is not None else ()
        )
        for snapshot_id in snapshots:
            self.log(f"[environment] snapshot reaped: {snapshot_id}")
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
