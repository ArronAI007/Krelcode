"""Retention decisions for project workspaces, independent of Environments."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Callable, Optional

from ..contracts.workspace_runtime import (
    ProjectWorkspace,
    ProjectWorkspaceStatus,
)
from .project_workspace_store import LocalProjectWorkspaceStore


@dataclass(frozen=True)
class WorkspaceRetentionPolicy:
    task_ttl_seconds: float = 24 * 60 * 60
    session_ttl_seconds: float = 7 * 24 * 60 * 60
    archive_project_workspaces: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "task_ttl_seconds",
            max(1.0, float(self.task_ttl_seconds)))
        object.__setattr__(
            self, "session_ttl_seconds",
            max(1.0, float(self.session_ttl_seconds)))


class WorkspaceRetentionReaper:
    def __init__(
        self,
        store: LocalProjectWorkspaceStore,
        *,
        policy: WorkspaceRetentionPolicy | None = None,
        interval_seconds: float = 3600.0,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.store = store
        self.policy = policy or WorkspaceRetentionPolicy()
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.log = log or (lambda _text: None)
        self._task: Optional[asyncio.Task[None]] = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(
            self._run(), name="workspace-retention-reaper")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def reap(self, *, now: float | None = None) -> tuple[str, ...]:
        current = time.time() if now is None else float(now)
        archived: list[str] = []
        for workspace in self.store.list_records():
            if (
                workspace.lease_id
                or workspace.status is ProjectWorkspaceStatus.ARCHIVED
            ):
                continue
            ttl = self._ttl(workspace)
            if ttl is None or current - workspace.updated_at < ttl:
                continue
            if self.store.archive(workspace.workspace_id) is not None:
                archived.append(workspace.workspace_id)
        return tuple(archived)

    async def _run(self) -> None:
        while True:
            try:
                for workspace_id in await asyncio.to_thread(self.reap):
                    self.log(
                        f"[workspace] retention archived: {workspace_id}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log(
                    f"[workspace] retention failed: "
                    f"{type(exc).__name__}: {exc}")
            await asyncio.sleep(self.interval_seconds)

    def _ttl(self, workspace: ProjectWorkspace) -> float | None:
        retention = workspace.retention.strip().lower()
        if retention == "task":
            return self.policy.task_ttl_seconds
        if retention == "session":
            return self.policy.session_ttl_seconds
        if retention == "project":
            return (
                self.policy.task_ttl_seconds
                if self.policy.archive_project_workspaces else None
            )
        return None


__all__ = [
    "WorkspaceRetentionPolicy",
    "WorkspaceRetentionReaper",
]
