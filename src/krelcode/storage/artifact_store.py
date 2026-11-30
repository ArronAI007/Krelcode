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
from krelcode.contracts.state_objects import GarbageCollectionResult
from krelcode.contracts.workspace_control import (
    WorkspaceFencingEvent,
    WorkspaceFencingEventType,
)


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
    ) -> None:
        self.root = Path(root)
        self.blobs = self.root / blobs_directory
        self.metadata = self.root / metadata_directory
        self._lock = threading.RLock()
        self.metrics_store = metrics_store
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.metadata.mkdir(parents=True, exist_ok=True)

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
        provenance: ArtifactProvenance | Mapping[str, object] | None = None,
        version_group_id: str = "",
        previous_artifact_id: str = "",
        metadata: Optional[Mapping[str, object]] = None,
    ) -> ArtifactRef:
        payload = bytes(data)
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
                provenance=resolved_provenance,
                version_group_id=resolved_version_group,
                previous_artifact_id=resolved_previous,
                metadata=(
                    dict(metadata or {})
                ),
            )
            _atomic_write_json(metadata_path, ref.as_dict())
            return ref

    def get(self, artifact_id: str) -> bytes:
        digest = _digest_from_id(artifact_id)
        with self._lock:
            path = self._blob_path(digest)
            try:
                payload = path.read_bytes()
            except FileNotFoundError as exc:
                raise ArtifactNotFound(artifact_id) from exc
            if hashlib.sha256(payload).hexdigest() != digest:
                raise ArtifactIntegrityError(
                    f"artifact integrity check failed: {artifact_id}")
            return payload

    def stat(self, artifact_id: str) -> ArtifactRef:
        digest = _digest_from_id(artifact_id)
        with self._lock:
            blob_path = self._blob_path(digest)
            if not blob_path.is_file():
                raise ArtifactNotFound(artifact_id)
            metadata = self._read_metadata(digest)
            if metadata is None:
                return ArtifactRef(
                    artifact_id=f"sha256:{digest}",
                    digest=digest,
                    size=blob_path.stat().st_size,
                    created_at=blob_path.stat().st_mtime,
                )
            return metadata

    def list(self, *, limit: int = 100) -> Sequence[ArtifactRef]:
        if limit < 1:
            return ()
        refs: list[ArtifactRef] = []
        with self._lock:
            paths = sorted(
                self.metadata.glob("*.json"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
            for path in paths[:int(limit)]:
                ref = _read_ref(path)
                if ref is not None:
                    refs.append(ref)
        return tuple(refs)

    def transition(
        self,
        artifact_id: str,
        status: ArtifactStatus | str,
        *,
        actor: str = "",
        evidence: Optional[Mapping[str, object]] = None,
    ) -> ArtifactRef:
        current = self.stat(artifact_id)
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
        return updated

    def delete(self, artifact_id: str) -> bool:
        digest = _digest_from_id(artifact_id)
        with self._lock:
            current = self.stat(artifact_id)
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
            return deleted

    def lineage(self, artifact_id: str) -> tuple[ArtifactRef, ...]:
        values: list[ArtifactRef] = []
        seen: set[str] = set()
        current_id = str(artifact_id or "")
        while current_id and current_id not in seen:
            seen.add(current_id)
            current = self.stat(current_id)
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
        ("version_group_id", version_group_id, current.version_group_id),
        ("previous_artifact_id", previous_artifact_id,
         current.previous_artifact_id),
    ):
        if supplied not in ("", None) and str(supplied) != str(existing):
            conflicts.append(field_name)
    if expires_at is not None and current.expires_at != expires_at:
        conflicts.append("expires_at")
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
