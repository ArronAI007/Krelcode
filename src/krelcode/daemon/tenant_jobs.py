"""Per-tenant durable job managers and stores."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Tuple

from .paths import DaemonPaths
from .storage import JobRecordStore
from ..core.events import AgentEvent, EventBus
from ..jobs import ShellJobManager


def tenant_job_resources(
    server: Any,
    tenant_id: str,
) -> Tuple[ShellJobManager, JobRecordStore, Path]:
    key = str(tenant_id or "")
    if not key:
        return server.jobs, server.job_store, server.workspace_root
    existing = server._tenant_jobs.get(key)
    if existing is not None:
        manager, store, _bus = existing
        return manager, store, Path(
            manager.workspace_root or server.workspace_root)
    record = server.tenants.get(key)
    workspace = (
        Path(record.workspace_root)
        if record is not None and record.workspace_root
        else server.workspace_root
    )
    workspace.mkdir(parents=True, exist_ok=True)
    paths = DaemonPaths(workspace).ensure()
    store = JobRecordStore(paths, redactor=server.redactor)
    bus = EventBus()
    manager = ShellJobManager(
        bus, workspace_root=workspace, redactor=server.redactor)

    async def persist(event: AgentEvent) -> None:
        await server._on_job_event(event, store=store, manager=manager)

    bus.subscribe(persist)
    server._tenant_jobs[key] = (manager, store, bus)
    return manager, store, workspace


__all__ = ["tenant_job_resources"]
