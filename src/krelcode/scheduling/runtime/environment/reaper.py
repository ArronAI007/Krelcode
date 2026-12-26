"""Background idle Environment reaper."""

from __future__ import annotations

import asyncio
from typing import Callable, Mapping, Optional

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
        prewarm_metrics_provider: Optional[Callable[[], Mapping[str, object]]] = None,
    ) -> None:
        self.pool = pool
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.log = log or (lambda _text: None)
        self.snapshot_max_age_seconds = (
            max(0.0, float(snapshot_max_age_seconds))
            if snapshot_max_age_seconds is not None else None
        )
        self.keep_latest_snapshots = max(0, int(keep_latest_snapshots))
        self.prewarm_metrics_provider = prewarm_metrics_provider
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
        if self.prewarm_metrics_provider is not None:
            metrics = self.prewarm_metrics_provider()
            await self.pool.replenish_prewarm(
                queue_depth=_int_value(metrics.get("queued"), 0),
                p95_wait_ms=_float_value(
                    metrics.get("queue_wait_p95_ms"), 0.0),
                storage_pressure=_float_value(
                    metrics.get("storage_pressure"), 0.0),
                image_pull_ms=_float_value(
                    metrics.get("image_pull_ms"), 0.0),
            )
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


def _int_value(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float_value(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


__all__ = ["EnvironmentIdleReaper"]
