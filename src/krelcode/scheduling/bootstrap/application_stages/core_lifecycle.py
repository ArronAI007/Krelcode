"""Storage and environment lifecycle startup for the core build stage."""

from __future__ import annotations

from functools import partial
from typing import Optional, Protocol

from krelcode.decision.agent.turn.entry.runtime import AgentRuntime
from krelcode.contracts.storage_lifecycle import StorageLifecycleAction, StorageObjectKind
from krelcode.contracts.storage_scope import StorageAccessScope
from krelcode.scheduling.daemon.environment_gateway import EnvironmentHttpGateway
from krelcode.scheduling.runtime.environment import EnvironmentIdleReaper, EnvironmentPool
from krelcode.scheduling.runtime.environment.local import LocalEnvironmentProvisioner
from krelcode.scheduling.runtime.environment.mounts import LocalWorkspaceMountAdapter
from krelcode.scheduling.runtime.execution.resources import RuntimeResourceAdapter
from krelcode.state.storage.artifact_store import LocalArtifactStore
from krelcode.state.storage.storage_lifecycle import LocalStorageLifecycleReaper, LocalStorageLifecycleRegistry
from krelcode.state.storage.storage_lifecycle_metrics_store import LocalStorageLifecycleMetricsStore
from krelcode.state.storage.project_workspace_store import LocalPartitionedProjectWorkspaceStore
from krelcode.state.storage.wait_store import LocalWaitRecordStore
from krelcode.state.storage.wake_store import LocalWakeInbox
from krelcode.state.storage.workspace_retention import WorkspaceRetentionReaper
from ..environment_lifecycle import close_environment_runtime
from .context import ApplicationBuildContext


class _WaitExecutor(Protocol):
    async def start(self) -> None: ...

    async def stop(self) -> None: ...


async def start_core_lifecycle(
    context: ApplicationBuildContext,
    runtime: AgentRuntime,
    *,
    environment_runtime: LocalEnvironmentProvisioner,
    environment_pool: EnvironmentPool,
    environment_reaper: EnvironmentIdleReaper,
    artifact_store: LocalArtifactStore,
    storage_lifecycle_registry: LocalStorageLifecycleRegistry,
    storage_lifecycle_metrics_store: LocalStorageLifecycleMetricsStore,
    wait_executor: _WaitExecutor,
    http_gateway: Optional[EnvironmentHttpGateway],
    wait_store: LocalWaitRecordStore,
    wake_inbox: LocalWakeInbox,
    workspace_store: LocalPartitionedProjectWorkspaceStore,
) -> None:
    def artifact_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        object_id = str(getattr(record, "object_id", "") or "")
        if not object_id:
            return False
        record_scope = getattr(record, "scope", None)
        scope = StorageAccessScope(
            tenant_id=str(getattr(record_scope, "tenant_id", "") or ""),
            principal_id=str(
                getattr(record_scope, "principal_id", "") or ""),
            project_id=str(getattr(record_scope, "project_id", "") or ""),
            workspace_id=str(getattr(record_scope, "project_id", "") or ""),
            session_id=str(getattr(record_scope, "session_id", "") or ""),
            task_id=str(getattr(record_scope, "task_id", "") or ""),
            strict=context.enterprise_policy.enabled,
        )
        if action is StorageLifecycleAction.DELETE:
            return artifact_store.delete(object_id, scope=scope)
        if action is StorageLifecycleAction.ARCHIVE_COLD:
            artifact_store.transition(object_id, "archived", scope=scope)
            return True
        return True

    def snapshot_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        if action is StorageLifecycleAction.DELETE:
            return environment_runtime.delete_snapshot(
                str(getattr(record, "object_id", "") or ""),
                str(getattr(record, "location", "") or ""),
            )
        return True

    def cache_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        if action is StorageLifecycleAction.DELETE:
            delete = getattr(
                runtime.shared_workspace_cache, "delete_entry", None)
            return bool(delete(
                str(getattr(record, "object_id", "") or ""))
                if callable(delete) else False)
        return True

    def resource_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        if action is StorageLifecycleAction.DELETE:
            delete = getattr(runtime.data_plane_port, "delete", None)
            return bool(delete(
                str(getattr(record, "object_id", "") or ""))
                if callable(delete) else False)
        return True

    storage_lifecycle_reaper = LocalStorageLifecycleReaper(
        storage_lifecycle_registry,
        handlers={
            StorageObjectKind.ARTIFACT: artifact_lifecycle_handler,
            StorageObjectKind.EVIDENCE: artifact_lifecycle_handler,
            StorageObjectKind.SNAPSHOT: snapshot_lifecycle_handler,
            StorageObjectKind.CACHE: cache_lifecycle_handler,
            StorageObjectKind.RESOURCE: resource_lifecycle_handler,
        },
        metrics_store=storage_lifecycle_metrics_store,
        reference_count_provider=getattr(
            runtime.object_reference_registry,
            "strong_reference_count",
            None,
        ),
        cost_ledger=runtime.cost_ledger,
    )
    runtime.storage_lifecycle_registry = storage_lifecycle_registry
    runtime.storage_lifecycle_reaper = storage_lifecycle_reaper
    runtime.storage_lifecycle_metrics_store = (
        storage_lifecycle_metrics_store)
    workspace_retention_reaper = WorkspaceRetentionReaper(
        workspace_store,
        interval_seconds=3600.0,
        log=context.note,
        wait_store=wait_store,
        wake_inbox=wake_inbox,
        environment_pool=environment_pool,
        storage_lifecycle_reaper=storage_lifecycle_reaper,
    )
    runtime.workspace_retention_reaper = workspace_retention_reaper
    runtime.workspace_mount_port = LocalWorkspaceMountAdapter()

    runtime.resource_registry.register(RuntimeResourceAdapter(
        "environment_pool",
        partial(
            close_environment_runtime,
            http_gateway=http_gateway,
            wait_executor=wait_executor,
            storage_lifecycle_reaper=storage_lifecycle_reaper,
            workspace_retention_reaper=workspace_retention_reaper,
            environment_reaper=environment_reaper,
            environment_pool=environment_pool,
        ),
    ))
    await environment_reaper.start()
    await storage_lifecycle_reaper.start()
    await workspace_retention_reaper.start()
    await wait_executor.start()


__all__ = ["start_core_lifecycle"]
