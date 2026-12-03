"""Local content-addressed Artifact Store.

Artifacts are immutable deliverable bytes.  They are deliberately separate
from Workspace files, Event Log records and state snapshots: a workspace can be
edited, an event log is append-only, and a state snapshot is a recovery point.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Optional, Sequence

from krelcode.contracts.artifact import (
    ArtifactProvenance,
    ArtifactRef,
    ArtifactStatus,
    ArtifactStorePort,
)
from krelcode.contracts.state_pointers import GarbageCollectionResult
from krelcode.contracts.storage_scope import StorageAccessScope, StorageScopeError
from krelcode.contracts.storage_lifecycle import StorageRetentionClass
from krelcode.contracts.storage_lifecycle import (
    StorageLifecycleRecord,
    StorageLifecycleStatus,
    StorageObjectKind,
    StorageScope,
    StorageTemperature,
)
from krelcode.contracts.workspace_control import (
    WorkspaceFencingEvent,
    WorkspaceFencingEventType,
)
from .artifact_metadata_index import LocalArtifactMetadataIndex
from .runtime_catalog import register_artifact


class ArtifactStoreError(RuntimeError):
    """Base error for local artifact persistence."""


class ArtifactNotFound(ArtifactStoreError, KeyError):
    """The requested content address is absent."""


class ArtifactIntegrityError(ArtifactStoreError):
    """Stored bytes no longer match their content address."""


class ArtifactTransitionError(ArtifactStoreError, ValueError):
    """An artifact lifecycle transition is not allowed."""


class ArtifactMetadataConflict(ArtifactStoreError):
    """A repeated put attempted to change immutable Artifact metadata."""


class ArtifactDeleteDenied(ArtifactStoreError):
    """An Artifact cannot be deleted in its current lifecycle state."""


class LocalArtifactStore(ArtifactStorePort):
    """Content-addressed local artifact store with atomic metadata writes."""

    def __init__(
        self,
        root: Path,
        *,
        blobs_directory: str = "blobs",
        metadata_directory: str = "metadata",
        metrics_store: object | None = None,
        lifecycle_metrics_store: object | None = None,
        metadata_index: LocalArtifactMetadataIndex | None = None,
        lifecycle_registry: object | None = None,
        state_object_catalog: object | None = None,
        require_scope: bool = False,
    ) -> None:
        self.root = Path(root)
        self.blobs = self.root / blobs_directory
        self.metadata = self.root / metadata_directory
        self._lock = threading.RLock()
        self.metrics_store = metrics_store
        self.lifecycle_metrics_store = lifecycle_metrics_store
        self.lifecycle_registry = lifecycle_registry
        self.state_object_catalog = state_object_catalog
        self.require_scope = bool(require_scope)
        self.metadata_index = metadata_index or LocalArtifactMetadataIndex(
            self.root / "metadata-index.sqlite3")
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.metadata.mkdir(parents=True, exist_ok=True)
        if self.metadata_index.counts().get("total", 0) == 0:
            self.metadata_index.rebuild_from_metadata_directory(self.metadata)

    def put(
        self,
        data: bytes,
        *,
        media_type: str = "application/octet-stream",
        name: str = "",
        status: ArtifactStatus | str | None = None,
        creator: str = "",
        source: str = "",
        session_id: str = "",
        task_id: str = "",
        permission_scope: str = "task",
        expires_at: float | None = None,
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        retention_class: StorageRetentionClass | str = (
            StorageRetentionClass.TASK),
        provenance: ArtifactProvenance | Mapping[str, object] | None = None,
        version_group_id: str = "",
        previous_artifact_id: str = "",
        metadata: Optional[Mapping[str, object]] = None,
    ) -> ArtifactRef:
        payload = bytes(data)
        workspace_id = str((metadata or {}).get("workspace_id") or "")
        if self.require_scope and (
            not tenant_id
            or not principal_id
            or not workspace_id
        ):
            raise StorageScopeError(
                "企业 Artifact 写入缺少 tenant/principal/workspace 作用域")
        digest = hashlib.sha256(payload).hexdigest()
        artifact_id = f"sha256:{digest}"
        blob_path = self._blob_path(digest)
        metadata_path = self._metadata_path(digest)
        with self._lock:
            if not blob_path.is_file():
                _atomic_write_bytes(blob_path, payload)
            else:
                existing = blob_path.read_bytes()
                if hashlib.sha256(existing).hexdigest() != digest:
                    _atomic_write_bytes(blob_path, payload)
            existing_ref = (
                self._read_metadata(digest)
                if metadata_path.exists() else None
            )
            resolved_provenance = _resolve_provenance(
                provenance,
                creator=creator,
                source=source,
                session_id=session_id,
                task_id=task_id,
            )
            resolved_version_group = str(version_group_id or "")
            resolved_previous = str(previous_artifact_id or "").strip()
            if resolved_previous:
                if resolved_previous == artifact_id:
                    raise ArtifactMetadataConflict(
                        "Artifact 不能引用自身作为上一版本")
                previous = self.stat(resolved_previous)
                if (
                    resolved_version_group
                    and previous.version_group_id
                    and resolved_version_group != previous.version_group_id
                ):
                    raise ArtifactMetadataConflict(
                        "Artifact Version Group 与上一版本不一致")
                resolved_version_group = (
                    resolved_version_group
                    or previous.version_group_id
                    or previous.artifact_id
                )
                self._record_metric(
                    WorkspaceFencingEventType.ARTIFACT_LINEAGE_CREATED,
                    task_id=task_id,
                    metadata={
                        "artifact_id": artifact_id,
                        "previous_artifact_id": resolved_previous,
                        "version_group_id": resolved_version_group,
                    },
            )
            if existing_ref is not None:
                try:
                    _validate_repeated_put(
                        existing_ref,
                        media_type=media_type,
                        name=name,
                        creator=creator,
                        source=source,
                        session_id=session_id,
                        task_id=task_id,
                        permission_scope=permission_scope,
                        expires_at=expires_at,
                        tenant_id=tenant_id,
                        principal_id=principal_id,
                        project_id=project_id,
                        retention_class=retention_class,
                        provenance=resolved_provenance,
                        version_group_id=resolved_version_group,
                        previous_artifact_id=resolved_previous,
                        metadata=metadata,
                    )
                except ArtifactMetadataConflict:
                    self._record_metric(
                        WorkspaceFencingEventType.ARTIFACT_METADATA_CONFLICT,
                        task_id=task_id,
                        metadata={"artifact_id": artifact_id},
                    )
                    raise
                return existing_ref
            ref = ArtifactRef(
                artifact_id=artifact_id,
                digest=digest,
                media_type=media_type,
                size=len(payload),
                name=name,
                created_at=float(
                    metadata_path.stat().st_mtime
                    if metadata_path.exists() else 0.0
                ) or _now(),
                status=(
                    status
                    if status is not None
                    else ArtifactStatus.DRAFT
                ),
                creator=creator,
                source=source,
                session_id=session_id,
                task_id=task_id,
                permission_scope=permission_scope,
                expires_at=expires_at,
                tenant_id=tenant_id,
                principal_id=principal_id,
                project_id=project_id,
                retention_class=retention_class,
                provenance=resolved_provenance,
                version_group_id=resolved_version_group,
                previous_artifact_id=resolved_previous,
                metadata=(
                    dict(metadata or {})
                ),
            )
            _atomic_write_json(metadata_path, ref.as_dict())
            self.metadata_index.upsert(ref)
            self._record_lifecycle("recorded", ref)
            register_artifact(
                self.state_object_catalog,
                ref,
                workspace_id=str(
                    ref.metadata.get("workspace_id") or ref.project_id),
            )
            return ref

    def get(
        self,
        artifact_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> bytes:
        digest = _digest_from_id(artifact_id)
        with self._lock:
            if self.require_scope and (
                scope is None
                or not scope.tenant_id
                or not scope.workspace_id
            ):
                raise StorageScopeError(
                    "企业 Artifact 读取缺少 tenant/workspace 作用域")
            if scope is not None:
                scope.validate()
            metadata = self._read_metadata(digest)
            if scope is not None and (
                metadata is None
                or not _scope_allows_artifact(metadata, scope)
            ):
                raise ArtifactNotFound(artifact_id)
            path = self._blob_path(digest)
            try:
                payload = path.read_bytes()
            except FileNotFoundError as exc:
                raise ArtifactNotFound(artifact_id) from exc
            if hashlib.sha256(payload).hexdigest() != digest:
                raise ArtifactIntegrityError(
                    f"artifact integrity check failed: {artifact_id}")
            self.metadata_index.touch(artifact_id)
            self._touch_lifecycle(artifact_id)
            record_access = getattr(
                self.state_object_catalog, "record_access", None)
            if callable(record_access):
                artifact = (
                    metadata
                    if metadata is not None
                    else self.stat(artifact_id, scope=scope)
                )
                try:
                    record_access(
                        artifact_id,
                        principal_id=str(artifact.principal_id or ""),
                        workspace_id=str(
                            artifact.metadata.get(
                                "workspace_id", "") or ""),
                        task_id=str(artifact.task_id or ""),
                    )
                except KeyError:
                    pass
            return payload

    def stat(
        self,
        artifact_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> ArtifactRef:
        digest = _digest_from_id(artifact_id)
        with self._lock:
            if self.require_scope and (
                scope is None
                or not scope.tenant_id
                or not scope.workspace_id
            ):
                raise StorageScopeError(
                    "企业 Artifact 读取缺少 tenant/workspace 作用域")
            if scope is not None:
                scope.validate()
            blob_path = self._blob_path(digest)
            if not blob_path.is_file():
                raise ArtifactNotFound(artifact_id)
            metadata = self._read_metadata(digest)
            if metadata is None:
                metadata = ArtifactRef(
                    artifact_id=f"sha256:{digest}",
                    digest=digest,
                    size=blob_path.stat().st_size,
                    created_at=blob_path.stat().st_mtime,
                )
            if scope is not None and not _scope_allows_artifact(
                    metadata, scope):
                raise ArtifactNotFound(artifact_id)
            return metadata

    def list(
        self,
        *,
        limit: int = 100,
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        task_id: str = "",
        status: ArtifactStatus | str | None = None,
    ) -> Sequence[ArtifactRef]:
        if limit < 1:
            return ()
        return self.metadata_index.list(
            limit=limit,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            task_id=task_id,
            status=status,
        )

    def transition(
        self,
        artifact_id: str,
        status: ArtifactStatus | str,
        *,
        actor: str = "",
        evidence: Optional[Mapping[str, object]] = None,
        scope: StorageAccessScope | None = None,
    ) -> ArtifactRef:
        current = self.stat(artifact_id, scope=scope)
        target = ArtifactStatus(status)
        if target is ArtifactStatus(current.status):
            return current
        allowed = _TRANSITIONS[ArtifactStatus(current.status)]
        if target not in allowed:
            raise ArtifactTransitionError(
                f"非法 artifact 状态迁移: "
                f"{ArtifactStatus(current.status).value} -> "
                f"{target.value}")
        history_raw = current.metadata.get("status_history")
        history = (
            [dict(item) for item in history_raw if isinstance(item, Mapping)]
            if isinstance(history_raw, list) else []
        )
        transitioned_at = _now()
        history.append({
            "from": ArtifactStatus(current.status).value,
            "to": target.value,
            "actor": str(actor or ""),
            "evidence": dict(evidence or {}),
            "at": transitioned_at,
        })
        updated = replace(
            current,
            status=target,
            metadata={
                **dict(current.metadata),
                "status_history": history,
                "status_updated_at": transitioned_at,
                "status_reason": str((evidence or {}).get("reason") or ""),
            },
        )
        self._write_metadata(updated)
        self.metadata_index.upsert(updated)
        self._record_lifecycle("recorded", updated)
        register_artifact(
            self.state_object_catalog,
            updated,
            workspace_id=str(
                updated.metadata.get("workspace_id")
                or updated.project_id),
        )
        return updated

    def delete(
        self,
        artifact_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> bool:
        digest = _digest_from_id(artifact_id)
        with self._lock:
            current = self.stat(artifact_id, scope=scope)
            if ArtifactStatus(current.status) is ArtifactStatus.PUBLISHED:
                self._record_metric(
                    WorkspaceFencingEventType.PUBLISHED_ARTIFACT_DELETE_REJECTED,
                    task_id=current.task_id,
                    metadata={"artifact_id": artifact_id},
                )
                raise ArtifactDeleteDenied(
                    "Published Artifact 不允许直接删除")
            deleted = False
            for path in (
                self._metadata_path(digest),
                self._blob_path(digest),
            ):
                try:
                    path.unlink()
                    deleted = True
                except FileNotFoundError:
                    continue
            if deleted:
                self.metadata_index.delete(artifact_id)
                self._record_lifecycle("deleted", current)
                mark_stale = getattr(
                    self.state_object_catalog, "mark_derived_stale", None)
                if callable(mark_stale):
                    try:
                        mark_stale(artifact_id)
                    except KeyError:
                        pass
            return deleted

    def lineage(
        self,
        artifact_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> tuple[ArtifactRef, ...]:
        values: list[ArtifactRef] = []
        seen: set[str] = set()
        current_id = str(artifact_id or "")
        while current_id and current_id not in seen:
            seen.add(current_id)
            current = self.stat(current_id, scope=scope)
            values.append(current)
            current_id = current.previous_artifact_id
        return tuple(values)

    def garbage_collect(
        self,
        candidates: Sequence[str],
        *,
        reference_registry: object | None = None,
        protected: Sequence[str] = (),
        dry_run: bool = False,
    ) -> GarbageCollectionResult:
        protected_set = set(protected)
        references_to = getattr(
            reference_registry, "references_to", None)
        candidate_ids = tuple(dict.fromkeys(
            str(item).strip() for item in candidates if str(item).strip()))
        protected_ids: list[str] = []
        for artifact_id in candidate_ids:
            try:
                status = ArtifactStatus(self.stat(artifact_id).status)
            except (ArtifactNotFound, ArtifactIntegrityError):
                status = ArtifactStatus.DELETED
            referenced = False
            if callable(references_to):
                referenced = bool(references_to(
                    artifact_id, strong_only=True))
            if (
                artifact_id in protected_set
                or status is ArtifactStatus.PUBLISHED
                or referenced
            ):
                protected_ids.append(artifact_id)
        collectable = [
            item for item in candidate_ids if item not in protected_ids
        ]
        collected: list[str] = []
        errors: list[str] = []
        if not dry_run:
            for artifact_id in collectable:
                try:
                    if self.delete(artifact_id):
                        collected.append(artifact_id)
                except Exception as exc:
                    errors.append(
                        f"{artifact_id}: {type(exc).__name__}: {exc}")
        return GarbageCollectionResult(
            candidate_ids=candidate_ids,
            collected_ids=tuple(collected),
            protected_ids=tuple(protected_ids),
            errors=tuple(errors),
        )

    def _write_metadata(self, ref: ArtifactRef) -> None:
        digest = _digest_from_id(ref.artifact_id)
        with self._lock:
            if not self._blob_path(digest).is_file():
                raise ArtifactNotFound(ref.artifact_id)
            _atomic_write_json(self._metadata_path(digest), ref.as_dict())

    def _read_metadata(self, digest: str) -> Optional[ArtifactRef]:
        path = self._metadata_path(digest)
        ref = _read_ref(path)
        if ref is None:
            return None
        if ref.digest != digest:
            raise ArtifactIntegrityError(
                f"artifact metadata digest mismatch: {path.name}")
        return ref

    def _blob_path(self, digest: str) -> Path:
        return self.blobs / digest

    def _metadata_path(self, digest: str) -> Path:
        return self.metadata / f"{digest}.json"

    def _record_metric(
        self,
        event_type: WorkspaceFencingEventType,
        *,
        task_id: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        recorder = getattr(self.metrics_store, "record", None)
        if not callable(recorder):
            return
        try:
            recorder(WorkspaceFencingEvent(
                event_type=event_type,
                task_id=task_id,
                metadata=dict(metadata or {}),
            ))
        except Exception:
            pass

    def _record_lifecycle(
        self,
        event_type: str,
        ref: ArtifactRef,
    ) -> None:
        recorder = getattr(self.lifecycle_metrics_store, "record", None)
        register = getattr(self.lifecycle_registry, "put", None)
        if callable(register):
            try:
                status = ArtifactStatus(ref.status)
                lifecycle_status = (
                    StorageLifecycleStatus.DELETED
                    if event_type == "deleted"
                    else StorageLifecycleStatus.ARCHIVED
                    if status is ArtifactStatus.ARCHIVED
                    else StorageLifecycleStatus.ACTIVE
                )
                temperature = (
                    StorageTemperature.ARCHIVED
                    if lifecycle_status in {
                        StorageLifecycleStatus.ARCHIVED,
                        StorageLifecycleStatus.DELETED,
                    }
                    else StorageTemperature.HOT
                )
                register(StorageLifecycleRecord(
                    object_id=ref.artifact_id,
                    object_kind=(
                        StorageObjectKind.EVIDENCE
                        if ref.metadata.get("evidence_type")
                        else StorageObjectKind.ARTIFACT
                    ),
                    scope=StorageScope(
                        tenant_id=ref.tenant_id,
                        principal_id=ref.principal_id,
                        project_id=ref.project_id,
                        session_id=ref.session_id,
                        task_id=ref.task_id,
                    ),
                    digest=ref.digest,
                    physical_backend="local-filesystem",
                    location=str(self._blob_path(ref.digest)),
                    size_bytes=ref.size,
                    created_at=ref.created_at,
                    updated_at=ref.last_accessed_at or ref.created_at,
                    last_accessed_at=ref.last_accessed_at,
                    expires_at=ref.expires_at,
                    retention_class=ref.retention_class,
                    temperature=temperature,
                    status=lifecycle_status,
                    terminal=status in {
                        ArtifactStatus.PUBLISHED,
                        ArtifactStatus.REJECTED,
                        ArtifactStatus.ARCHIVED,
                    },
                    metadata={
                        "artifact_status": status.value,
                        "evidence": bool(
                            ref.metadata.get("evidence_type")),
                    },
                ))
            except Exception:
                pass
        if not callable(recorder):
            return
        try:
            from krelcode.contracts.storage_lifecycle import (
                StorageLifecycleEvent,
            )

            recorder(StorageLifecycleEvent(
                event_type=event_type,
                object_kind=(
                    StorageObjectKind.EVIDENCE
                    if ref.metadata.get("evidence_type")
                    else StorageObjectKind.ARTIFACT
                ),
                object_id=ref.artifact_id,
                tenant_id=ref.tenant_id,
                size_bytes=ref.size,
                metadata={
                    "project_id": ref.project_id,
                    "principal_id": ref.principal_id,
                    "task_id": ref.task_id,
                    "retention_class": StorageRetentionClass(
                        ref.retention_class).value,
                },
            ))
        except Exception:
            pass

    def _touch_lifecycle(self, artifact_id: str) -> None:
        get = getattr(self.lifecycle_registry, "get", None)
        register = getattr(self.lifecycle_registry, "put", None)
        if not callable(get) or not callable(register):
            return
        try:
            current = get(artifact_id)
            if current is not None:
                register(replace(
                    current,
                    last_accessed_at=_now(),
                    updated_at=_now(),
                ))
        except Exception:
            pass


def _resolve_provenance(
    value: ArtifactProvenance | Mapping[str, object] | None,
    *,
    creator: str,
    source: str,
    session_id: str,
    task_id: str,
) -> ArtifactProvenance:
    if isinstance(value, ArtifactProvenance):
        provenance = value
    elif isinstance(value, Mapping):
        provenance = ArtifactProvenance.from_dict(value)
    else:
        provenance = ArtifactProvenance()
    return ArtifactProvenance(
        source_task_id=provenance.source_task_id or task_id,
        source_workspace_id=provenance.source_workspace_id,
        workspace_generation=provenance.workspace_generation,
        snapshot_id=provenance.snapshot_id,
        checkpoint_id=provenance.checkpoint_id,
        execution_epoch=provenance.execution_epoch,
        fence_token=provenance.fence_token,
        agent_id=provenance.agent_id or creator,
        input_refs=provenance.input_refs,
        metadata={
            **dict(provenance.metadata),
            "source": str(source or ""),
            "session_id": str(session_id or ""),
        },
    )


def _validate_repeated_put(
    current: ArtifactRef,
    *,
    media_type: str,
    name: str,
    creator: str,
    source: str,
    session_id: str,
    task_id: str,
    permission_scope: str,
    expires_at: float | None,
    tenant_id: str,
    principal_id: str,
    project_id: str,
    retention_class: StorageRetentionClass | str,
    provenance: ArtifactProvenance,
    version_group_id: str,
    previous_artifact_id: str,
    metadata: Mapping[str, object] | None,
) -> None:
    conflicts: list[str] = []
    for field_name, supplied, existing in (
        ("creator", creator, current.creator),
        ("source", source, current.source),
        ("session_id", session_id, current.session_id),
        ("task_id", task_id, current.task_id),
        ("permission_scope", permission_scope, current.permission_scope),
        ("tenant_id", tenant_id, current.tenant_id),
        ("principal_id", principal_id, current.principal_id),
        ("project_id", project_id, current.project_id),
        ("version_group_id", version_group_id, current.version_group_id),
        ("previous_artifact_id", previous_artifact_id,
         current.previous_artifact_id),
    ):
        if supplied not in ("", None) and str(supplied) != str(existing):
            conflicts.append(field_name)
    if expires_at is not None and current.expires_at != expires_at:
        conflicts.append("expires_at")
    if retention_class and StorageRetentionClass(retention_class) is not (
        StorageRetentionClass(current.retention_class)
    ):
        conflicts.append("retention_class")
    existing_provenance = (
        current.provenance
        if isinstance(current.provenance, ArtifactProvenance)
        else ArtifactProvenance()
    )
    for field_name in (
        "source_task_id", "source_workspace_id", "snapshot_id",
        "checkpoint_id", "fence_token", "agent_id",
    ):
        supplied = str(getattr(provenance, field_name) or "")
        existing = str(getattr(existing_provenance, field_name) or "")
        if supplied and supplied != existing:
            conflicts.append(f"provenance.{field_name}")
    if (
        provenance.workspace_generation
        and provenance.workspace_generation
        != existing_provenance.workspace_generation
    ):
        conflicts.append("provenance.workspace_generation")
    if (
        provenance.execution_epoch
        and provenance.execution_epoch
        != existing_provenance.execution_epoch
    ):
        conflicts.append("provenance.execution_epoch")
    if provenance.input_refs and tuple(provenance.input_refs) != tuple(
        existing_provenance.input_refs
    ):
        conflicts.append("provenance.input_refs")
    if metadata is not None:
        existing_metadata = dict(current.metadata)
        for key, value in metadata.items():
            if key not in existing_metadata:
                conflicts.append(f"metadata.{key}")
            elif existing_metadata[key] != value:
                conflicts.append(f"metadata.{key}")
    if conflicts:
        raise ArtifactMetadataConflict(
            "Artifact 元数据不可变，冲突字段: "
            + ", ".join(sorted(set(conflicts))))


def _digest_from_id(artifact_id: str) -> str:
    raw = str(artifact_id or "").strip()
    digest = raw.removeprefix("sha256:")
    if (
        len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest.lower())
    ):
        raise ArtifactNotFound(artifact_id)
    return digest.lower()


def _read_ref(path: Path) -> Optional[ArtifactRef]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, Mapping):
        return None
    try:
        return ArtifactRef.from_dict(raw)
    except (TypeError, ValueError):
        return None


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(temporary, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Mapping[str, object]) -> None:
    data = (
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ) + "\n"
    ).encode("utf-8")
    _atomic_write_bytes(path, data)


def _scope_allows_artifact(
    ref: ArtifactRef,
    scope: StorageAccessScope,
) -> bool:
    workspace_id = str(
        ref.metadata.get("workspace_id") or ref.project_id or "")
    provenance = ref.provenance
    agent_id = (
        provenance.agent_id
        if isinstance(provenance, ArtifactProvenance)
        else str(provenance.get("agent_id") or "")
    )
    return scope.allows({
        "tenant_id": ref.tenant_id,
        "organization_id": ref.metadata.get("organization_id", ""),
        "principal_id": ref.principal_id,
        "project_id": ref.project_id,
        "workspace_id": workspace_id,
        "agent_id": agent_id,
        "session_id": ref.session_id,
        "task_id": ref.task_id,
        "execution_id": ref.metadata.get("execution_id", ""),
    })


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _now() -> float:
    import time
    return time.time()


_TRANSITIONS: Mapping[ArtifactStatus, frozenset[ArtifactStatus]] = {
    ArtifactStatus.DRAFT: frozenset({
        ArtifactStatus.VALIDATING,
        ArtifactStatus.REJECTED,
        ArtifactStatus.ARCHIVED,
    }),
    ArtifactStatus.VALIDATING: frozenset({
        ArtifactStatus.READY,
        ArtifactStatus.REJECTED,
    }),
    ArtifactStatus.READY: frozenset({
        ArtifactStatus.PUBLISHED,
        ArtifactStatus.REJECTED,
        ArtifactStatus.ARCHIVED,
    }),
    ArtifactStatus.PUBLISHED: frozenset({ArtifactStatus.ARCHIVED}),
    ArtifactStatus.REJECTED: frozenset({ArtifactStatus.ARCHIVED}),
    ArtifactStatus.ARCHIVED: frozenset({ArtifactStatus.DELETED}),
    ArtifactStatus.DELETED: frozenset(),
}


__all__ = [
    "ArtifactIntegrityError",
    "ArtifactNotFound",
    "ArtifactStoreError",
    "ArtifactTransitionError",
    "LocalArtifactStore",
]
