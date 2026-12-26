"""Bootstrap registration for runtime objects in the unified catalog."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Iterable, Mapping

from krelcode.contracts.catalog import MetadataVisibility, PolicyRef
from krelcode.contracts.attribution import stable_project_id
from krelcode.contracts.derived_view import DerivedViewKind, DerivedViewWatermark
from krelcode.contracts.runtime_state import RuntimeTaskStatus
from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
)


def register_workspace(
    catalog: object,
    *,
    workspace_root: Path,
    workspace_id: str = "",
    tenant_id: str = "",
    project_id: str = "",
    principal_id: str = "",
    policy_ref: PolicyRef | None = None,
) -> StateObjectManifest:
    root = Path(workspace_root).resolve()
    resolved_id = str(workspace_id or (
        "workspace-" + hashlib.sha256(
            str(root).encode("utf-8")).hexdigest()[:16]
    ))
    manifest = StateObjectManifest(
        object_id=resolved_id,
        object_kind=StateObjectKind.WORKSPACE,
        scope=StateScope.PROJECT,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id or str(root),
        workspace_id=resolved_id,
        owner=principal_id,
        source=str(root),
        source_system="workspace-runtime",
        version="1",
        digest=hashlib.sha256(str(root).encode("utf-8")).hexdigest(),
        size_bytes=0,
        rebuildable=False,
        rebuild_cost_class=RebuildCostClass.NONE,
        retention_rule_id="workspace:project",
        status=StateObjectStatus.ACTIVE,
        sensitivity=(
            policy_ref.sensitivity if policy_ref is not None else "internal"),
        retention="project",
        consistency_class=StateConsistencyClass.OBJECT_VERSIONED,
        physical_backend="workspace_store",
        policy_ref=policy_ref or PolicyRef(
            policy_id="workspace-default",
            visibility=MetadataVisibility.PROJECT,
        ),
        metadata={"kind": "workspace", "root": str(root)},
    )
    _put(catalog, manifest)
    return manifest


def register_task_runtime_objects(
    catalog: object,
    task_runtime: object,
    *,
    workspace_root: Path,
    workspace_id: str = "",
) -> tuple[StateObjectManifest, ...]:
    list_tasks = getattr(task_runtime, "list_tasks", None)
    tasks = tuple(list_tasks()) if callable(list_tasks) else ()
    registered: list[StateObjectManifest] = []
    for task in tasks:
        if not isinstance(task, RuntimeTaskState):
            continue
        resolved_workspace = (
            task.workspace_id or workspace_id or str(Path(workspace_root)))
        grant = task.capability_grant
        tenant_id = str(getattr(grant, "tenant_id", "") or "")
        project_id = (
            task.attribution.project_id
            or stable_project_id(workspace_root)
        )
        principal_id = (
            task.attribution.principal_id or task.creator)
        encoded = json.dumps(
            task.to_dict() if hasattr(task, "to_dict") else str(task),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        task_manifest = StateObjectManifest(
            object_id=task.task_id,
            object_kind=StateObjectKind.TASK_STATE,
            scope=StateScope.TASK,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            workspace_id=resolved_workspace,
            agent_id=_agent_id(task),
            task_id=task.task_id,
            execution_id=_execution_id(task),
            owner=task.creator,
            source="task_runtime",
            source_system="task-runtime",
            version=str(task.sequence),
            generation=task.sequence,
            digest=digest,
            size_bytes=len(encoded),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="task:runtime",
            status=_task_status(task),
            sensitivity="internal",
            retention="task",
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="task_state_store",
            policy_ref=PolicyRef(
                policy_id="task-runtime-default",
                visibility=MetadataVisibility.PRIVATE,
                retention="task",
            ),
            metadata={
                "task_status": task.status.value,
                "root_task_id": task.root_task_id,
                "workspace_generation": task.workspace_generation,
            },
        )
        _put(catalog, task_manifest)
        registered.append(task_manifest)
        execution = StateObjectManifest(
            object_id=_execution_id(task),
            object_kind=StateObjectKind.EXECUTION,
            scope=StateScope.TASK,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            workspace_id=resolved_workspace,
            agent_id=_agent_id(task),
            task_id=task.task_id,
            execution_id=_execution_id(task),
            owner=task.executor or task.creator,
            source="execution_runtime",
            source_system="task-runtime",
            version=str(task.execution_epoch),
            generation=max(1, task.execution_epoch),
            digest=digest,
            size_bytes=len(encoded),
            rebuildable=False,
            rebuild_cost_class=RebuildCostClass.NONE,
            retention_rule_id="execution:task",
            status=_task_status(task),
            sensitivity="internal",
            retention="task",
            consistency_class=StateConsistencyClass.CAS,
            physical_backend="task_state_store",
            derived_from=(task.task_id,),
            policy_ref=PolicyRef(
                policy_id="execution-runtime-default",
                visibility=MetadataVisibility.PRIVATE,
                retention="task",
            ),
            metadata={
                "execution_epoch": task.execution_epoch,
                "worker_id": task.worker_id,
                "fence_token_present": bool(task.fence_token),
            },
        )
        _put(catalog, execution)
        registered.append(execution)
    return tuple(registered)


def register_derived_view(
    catalog: object,
    watermark: DerivedViewWatermark,
) -> StateObjectManifest:
    manifest = StateObjectManifest(
        object_id=watermark.view_id,
        object_kind=StateObjectKind.DERIVED_VIEW,
        scope=StateScope.PROJECT,
        workspace_id=str(watermark.metadata.get("workspace_id") or ""),
        source=watermark.view_id,
        source_system="derived-view-runtime",
        version=str(watermark.generation),
        generation=watermark.generation,
        digest=watermark.source_digest,
        size_bytes=0,
        rebuildable=True,
        rebuild_cost_class=RebuildCostClass.MODERATE,
        retention_rule_id=(
            "derived-view:"
            f"{str(getattr(watermark.kind, 'value', watermark.kind))}"
        ),
        status=_derived_status(watermark),
        sensitivity=str(watermark.metadata.get("sensitivity") or "internal"),
        retention="project",
        consistency_class=StateConsistencyClass.EVENTUAL_SEARCH,
        physical_backend="derived_index",
        policy_ref=PolicyRef(
            policy_id="derived-view-default",
            visibility=MetadataVisibility.PROJECT,
        ),
        metadata={
            "view_kind": DerivedViewKind(watermark.kind).value,
            "source_watermark": watermark.source_watermark,
            "indexed_at": watermark.indexed_at,
            "previous_generation": watermark.previous_generation,
        },
    )
    _put(catalog, manifest)
    return manifest


def register_existing_artifacts(
    catalog: object,
    artifact_store: object,
    *,
    workspace_id: str = "",
) -> int:
    list_artifacts = getattr(artifact_store, "list", None)
    if not callable(list_artifacts):
        return 0
    try:
        artifacts = tuple(list_artifacts(limit=1_000))
    except TypeError:
        artifacts = tuple(list_artifacts())
    count = 0
    for artifact in artifacts:
        manifest = artifact_manifest(artifact, workspace_id=workspace_id)
        if manifest is not None:
            _put(catalog, manifest)
            count += 1
    return count


def register_existing_evidence(
    catalog: object,
    evidence_store: object | None,
    *,
    workspace_id: str = "",
) -> int:
    list_evidence = getattr(evidence_store, "list", None)
    if not callable(list_evidence):
        return 0
    try:
        items = tuple(list_evidence(limit=1_000))
    except TypeError:
        items = tuple(list_evidence())
    count = 0
    for item in items:
        manifest = artifact_manifest(item, workspace_id=workspace_id)
        if manifest is not None:
            _put(
                catalog,
                replace(manifest, object_kind=StateObjectKind.EVIDENCE),
            )
            count += 1
    return count


def artifact_manifest(
    artifact: object,
    *,
    workspace_id: str,
) -> StateObjectManifest | None:
    artifact_id = str(getattr(artifact, "artifact_id", "") or "")
    if not artifact_id:
        return None
    provenance = getattr(artifact, "provenance", None)
    task_id = str(getattr(artifact, "task_id", "") or "")
    execution_epoch = max(
        0, int(getattr(provenance, "execution_epoch", 0) or 0))
    retention_class = getattr(artifact, "retention_class", "")
    retention = str(
        getattr(artifact, "retention", "")
        or getattr(retention_class, "value", retention_class)
        or ""
    )
    metadata = dict(getattr(artifact, "metadata", {}) or {})
    sensitivity = str(
        metadata.get("sensitivity")
        or getattr(artifact, "sensitivity", "")
        or "internal"
    )
    status_value = getattr(artifact, "status", "draft")
    artifact_status = str(getattr(status_value, "value", status_value))
    object_status = {
        "draft": StateObjectStatus.DRAFT,
        "validating": StateObjectStatus.DRAFT,
        "ready": StateObjectStatus.ACTIVE,
        "published": StateObjectStatus.ACTIVE,
        "rejected": StateObjectStatus.READ_BLOCKED,
        "archived": StateObjectStatus.ARCHIVED,
        "deleted": StateObjectStatus.DELETED,
    }.get(artifact_status, StateObjectStatus.DRAFT)
    return StateObjectManifest(
        object_id=artifact_id,
        object_kind=StateObjectKind.ARTIFACT,
        scope=StateScope.TASK if task_id else StateScope.PROJECT,
        tenant_id=str(getattr(artifact, "tenant_id", "") or ""),
        principal_id=str(
            getattr(artifact, "principal_id", "") or ""),
        project_id=str(getattr(artifact, "project_id", "") or ""),
        workspace_id=workspace_id or str(
            metadata.get("workspace_id") or ""),
        agent_id=str(
            getattr(provenance, "agent_id", "")
            or metadata.get("agent_id", "")
            or ""),
        execution_id=(
            f"execution:{task_id}:{execution_epoch}"
            if task_id and execution_epoch else ""),
        task_id=task_id,
        source=str(getattr(artifact, "uri", "") or ""),
        source_system="artifact-runtime",
        version=str(getattr(artifact, "version", "") or ""),
        digest=str(getattr(artifact, "digest", "") or ""),
        size_bytes=int(getattr(artifact, "size", 0) or 0),
        rebuildable=False,
        rebuild_cost_class=RebuildCostClass.NONE,
        retention_rule_id=f"artifact:{retention or 'task'}",
        status=object_status,
        sensitivity=sensitivity,
        retention=retention,
        consistency_class=StateConsistencyClass.OBJECT_VERSIONED,
        physical_backend="artifact_store",
        policy_ref=PolicyRef(
            policy_id="artifact-default",
            version=str(
                metadata.get("policy_version")
                or getattr(artifact, "policy_version", "")
                or "1"),
            sensitivity=sensitivity,
            visibility=(
                MetadataVisibility.PRIVATE
                if task_id else MetadataVisibility.PROJECT
            ),
            retention=retention,
        ),
        metadata={
            **metadata,
            "media_type": str(
                getattr(artifact, "media_type", "") or ""),
        },
    )


def register_artifact(
    catalog: object | None,
    artifact: object,
    *,
    workspace_id: str = "",
) -> StateObjectManifest | None:
    if catalog is None:
        return None
    manifest = artifact_manifest(artifact, workspace_id=workspace_id)
    if manifest is not None:
        _put(catalog, manifest)
    return manifest


def _put(catalog: object, manifest: StateObjectManifest) -> None:
    put = getattr(catalog, "put", None)
    if not callable(put):
        return
    get = getattr(catalog, "get", None)
    try:
        existing = get(manifest.object_id) if callable(get) else None
    except Exception:
        existing = None
    if existing is not None:
        left, right = existing.to_dict(), manifest.to_dict()
        for key in (
            "created_at", "updated_at", "last_used_at",
            "access_count", "last_verified_at", "manifest_digest",
        ):
            left.pop(key, None)
            right.pop(key, None)
        if left == right:
            # 启动时重复登记同一对象：跳过整份 catalog 重写和 lineage fsync。
            return
    put(manifest)


def _agent_id(task: RuntimeTaskState) -> str:
    grant = task.capability_grant
    value = getattr(grant, "metadata", {})
    if isinstance(value, Mapping):
        return str(value.get("agent_id") or "")
    return ""


def _execution_id(task: RuntimeTaskState) -> str:
    return f"execution:{task.task_id}:{task.execution_epoch}"


def _task_status(task: RuntimeTaskState) -> StateObjectStatus:
    value = task.status
    if value in {
        RuntimeTaskStatus.COMPLETED,
        RuntimeTaskStatus.RUNNING,
        RuntimeTaskStatus.QUEUED,
        RuntimeTaskStatus.WAITING,
        RuntimeTaskStatus.WAITING_STORAGE,
        RuntimeTaskStatus.PAUSED,
        RuntimeTaskStatus.RETRYING,
        RuntimeTaskStatus.CANCELLING,
    }:
        return StateObjectStatus.ACTIVE
    if value in {
        RuntimeTaskStatus.FAILED,
        RuntimeTaskStatus.CANCELLED,
        RuntimeTaskStatus.TIMED_OUT,
        RuntimeTaskStatus.INTERRUPTED,
    }:
        return StateObjectStatus.STALE
    return StateObjectStatus.ACTIVE


def _derived_status(watermark: DerivedViewWatermark) -> StateObjectStatus:
    status = str(
        getattr(watermark.status, "value", watermark.status))
    if status in {"ready", "empty"}:
        return StateObjectStatus.ACTIVE
    if status in {"degraded", "stale", "building"}:
        return StateObjectStatus.STALE
    if status in {"failed", "rolled_back"}:
        return StateObjectStatus.SUPERSEDED
    return StateObjectStatus.ACTIVE


__all__ = [
    "register_derived_view",
    "register_artifact",
    "register_existing_artifacts",
    "register_existing_evidence",
    "register_task_runtime_objects",
    "register_workspace",
]
