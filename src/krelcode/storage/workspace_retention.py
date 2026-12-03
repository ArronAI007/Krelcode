"""Retention decisions for project workspaces, independent of Environments."""

from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass
from typing import Callable, Optional, Protocol, Sequence

from krelcode.contracts.workspace_lifecycle import ProjectWorkspace
from krelcode.contracts.workspace_runtime import ProjectWorkspaceStatus


class _WorkspaceMetadataStorePort(Protocol):
    def list_records(self) -> Sequence[ProjectWorkspace]: ...

    def archive(self, workspace_id: str) -> ProjectWorkspace | None: ...

    def get(self, workspace_id: str) -> ProjectWorkspace | None: ...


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
        store: _WorkspaceMetadataStorePort,
        *,
        policy: WorkspaceRetentionPolicy | None = None,
        interval_seconds: float = 3600.0,
        log: Optional[Callable[[str], None]] = None,
        wait_store: object | None = None,
        wake_inbox: object | None = None,
        environment_pool: object | None = None,
        storage_lifecycle_reaper: object | None = None,
        derived_cleaner: Optional[
            Callable[[ProjectWorkspace], object]
        ] = None,
    ) -> None:
        self.store = store
        self.policy = policy or WorkspaceRetentionPolicy()
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.log = log or (lambda _text: None)
        self.wait_store = wait_store
        self.wake_inbox = wake_inbox
        self.environment_pool = environment_pool
        self.storage_lifecycle_reaper = storage_lifecycle_reaper
        self.derived_cleaner = derived_cleaner
        self._task: Optional[asyncio.Task[None]] = None
        self.last_cleanup_errors: tuple[str, ...] = ()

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
            archived_workspace = self.store.archive(
                workspace.workspace_id)
            if archived_workspace is not None:
                archived.append(workspace.workspace_id)
                self._record_workspace_lifecycle(archived_workspace)
        return tuple(archived)

    async def reap_async(
        self,
        *,
        now: float | None = None,
    ) -> tuple[str, ...]:
        archived = await asyncio.to_thread(self.reap, now=now)
        errors: list[str] = []
        for workspace_id in archived:
            workspace = self.store.get(workspace_id)
            if workspace is None:
                continue
            cancel = getattr(
                self.wait_store, "cancel_for_session", None)
            if callable(cancel):
                try:
                    cancel(workspace.session_id)
                except Exception as exc:
                    errors.append(
                        f"{workspace_id}: wait cleanup: "
                        f"{type(exc).__name__}: {exc}")
            cancel_wakes = getattr(
                self.wake_inbox, "cancel_for_session", None)
            if callable(cancel_wakes):
                try:
                    cancel_wakes(workspace.session_id)
                except Exception as exc:
                    errors.append(
                        f"{workspace_id}: wake cleanup: "
                        f"{type(exc).__name__}: {exc}")
            dispose = getattr(
                self.environment_pool, "dispose_workspace", None)
            if callable(dispose):
                try:
                    await dispose(workspace_id)
                except Exception as exc:
                    errors.append(
                        f"{workspace_id}: idle environment cleanup: "
                        f"{type(exc).__name__}: {exc}")
            continuation = workspace.latest_continuation
            environment_id = str(
                getattr(continuation, "environment_id", "") or "")
            purge = getattr(
                self.environment_pool,
                "purge_environment_snapshots",
                None,
            )
            if environment_id and callable(purge):
                try:
                    await purge(environment_id)
                except Exception as exc:
                    errors.append(
                        f"{workspace_id}: snapshot cleanup: "
                        f"{type(exc).__name__}: {exc}")
            if self.derived_cleaner is not None:
                try:
                    result = self.derived_cleaner(workspace)
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:
                    errors.append(
                        f"{workspace_id}: derived cleanup: "
                        f"{type(exc).__name__}: {exc}")
        self.last_cleanup_errors = tuple(errors)
        for error in errors:
            self.log(f"[workspace] cleanup failed: {error}")
        return archived

    def _record_workspace_lifecycle(self, workspace: object) -> None:
        record_lifecycle = getattr(
            self.storage_lifecycle_reaper,
            "record_workspace_archived",
            None,
        )
        if not callable(record_lifecycle):
            return
        try:
            record_lifecycle(workspace)
        except Exception as exc:
            self.last_cleanup_errors = (
                *self.last_cleanup_errors,
                f"lifecycle record: {type(exc).__name__}: {exc}",
            )

    async def _run(self) -> None:
        while True:
            try:
                for workspace_id in await self.reap_async():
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
