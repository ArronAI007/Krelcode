"""Helpers for the daemon composition root."""

# mypy: disable-error-code="no-any-return"

from __future__ import annotations

from typing import Any

from krelcode.contracts.storage_lifecycle import StorageLifecycleAction, StorageObjectKind
from krelcode.contracts.storage_scope import StorageAccessScope
from krelcode.state.storage.storage_lifecycle import LocalStorageLifecycleReaper

from typing import Callable
from krelcode.state.session.interactions import UserInputBroker


def _daemon_user_input_resolver(
    broker: UserInputBroker,
) -> Callable[[str, str, str, str], bool]:
    def resolve(
        task_id: str,
        request_id: str,
        content: str,
        action: str,
    ) -> bool:
        del task_id
        if action == "cancel":
            return broker.cancel_request(request_id)
        return broker.resolve(
            content, request_id=request_id).accepted

    return resolve


def build_storage_lifecycle_reaper(
    *,
    storage_lifecycle_registry: Any,
    storage_lifecycle_metrics_store: Any,
    artifact_store: Any,
    environment_runtime: Any,
    agent_runtime: Any,
    enterprise_enabled: bool,
) -> Any:
    """Build the storage lifecycle reaper with its per-object-kind handlers."""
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
            strict=enterprise_enabled,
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
                agent_runtime.shared_workspace_cache, "delete_entry", None)
            return bool(delete(
                str(getattr(record, "object_id", "") or ""))
                if callable(delete) else False)
        return True

    def resource_lifecycle_handler(
        record: object,
        action: StorageLifecycleAction,
    ) -> bool:
        if action is StorageLifecycleAction.DELETE:
            delete = getattr(agent_runtime.data_plane_port, "delete", None)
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
            agent_runtime.object_reference_registry,
            "strong_reference_count",
            None,
        ),
        cost_ledger=agent_runtime.cost_ledger,
    )
    return storage_lifecycle_reaper
