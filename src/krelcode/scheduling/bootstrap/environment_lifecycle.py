"""Shared environment resource cleanup for CLI and daemon composition."""

from __future__ import annotations

from typing import Optional, Protocol

from krelcode.scheduling.daemon.environment_gateway import EnvironmentHttpGateway
from krelcode.scheduling.runtime.environment import EnvironmentIdleReaper, EnvironmentPool
from krelcode.state.storage.storage_lifecycle import LocalStorageLifecycleReaper
from krelcode.state.storage.workspace_retention import WorkspaceRetentionReaper


class WaitExecutor(Protocol):
    async def stop(self) -> None: ...


async def close_environment_runtime(
    *,
    http_gateway: Optional[EnvironmentHttpGateway],
    wait_executor: WaitExecutor,
    storage_lifecycle_reaper: LocalStorageLifecycleReaper,
    workspace_retention_reaper: WorkspaceRetentionReaper,
    environment_reaper: EnvironmentIdleReaper,
    environment_pool: EnvironmentPool,
) -> None:
    if http_gateway is not None:
        http_gateway.stop()
    await wait_executor.stop()
    await storage_lifecycle_reaper.stop()
    await workspace_retention_reaper.stop()
    await environment_reaper.stop()
    await environment_pool.close()


__all__ = ["close_environment_runtime"]
