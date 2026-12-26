"""Immutable evidence storage separate from deliverable artifacts."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Mapping, Sequence

from krelcode.contracts.artifact import ArtifactProvenance, ArtifactRef, ArtifactStatus
from krelcode.contracts.storage_scope import StorageAccessScope
from krelcode.contracts.storage_lifecycle import StorageRetentionClass
from krelcode.contracts.state_objects import StateObjectKind
from .artifact_store import LocalArtifactStore
from .runtime_catalog import artifact_manifest


class LocalEvidenceStore:
    def __init__(
        self,
        root: Path,
        *,
        lifecycle_registry: object | None = None,
        lifecycle_metrics_store: object | None = None,
        state_object_catalog: object | None = None,
        require_scope: bool = False,
    ) -> None:
        self.state_object_catalog = state_object_catalog
        self.store = LocalArtifactStore(
            root,
            lifecycle_registry=lifecycle_registry,
            lifecycle_metrics_store=lifecycle_metrics_store,
            state_object_catalog=state_object_catalog,
            require_scope=require_scope,
        )
        self.root = self.store.root

    def put(
        self,
        data: bytes,
        *,
        name: str,
        evidence_type: str,
        creator: str = "",
        source: str = "",
        session_id: str = "",
        task_id: str = "",
        media_type: str = "application/octet-stream",
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        retention_class: StorageRetentionClass | str = (
            StorageRetentionClass.TASK),
        expires_at: float | None = None,
        provenance: ArtifactProvenance | Mapping[str, object] | None = None,
        version_group_id: str = "",
        previous_artifact_id: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> ArtifactRef:
        ref = self.store.put(
            data,
            media_type=media_type,
            name=name,
            status=ArtifactStatus.READY,
            creator=creator,
            source=source,
            session_id=session_id,
            task_id=task_id,
            permission_scope="task",
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            retention_class=retention_class,
            expires_at=expires_at,
            provenance=provenance,
            version_group_id=version_group_id,
            previous_artifact_id=previous_artifact_id,
            metadata={
                **dict(metadata or {}),
                "evidence_type": str(evidence_type or ""),
                "runtime_workspace_derived": True,
            },
        )
        self._register_evidence(ref)
        return ref

    def get(
        self,
        evidence_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> bytes:
        return self.store.get(evidence_id, scope=scope)

    def stat(
        self,
        evidence_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> ArtifactRef:
        return self.store.stat(evidence_id, scope=scope)

    def list(
        self,
        *,
        limit: int = 100,
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        task_id: str = "",
    ) -> Sequence[ArtifactRef]:
        return self.store.list(
            limit=limit,
            tenant_id=tenant_id,
            principal_id=principal_id,
            project_id=project_id,
            task_id=task_id,
        )

    def delete(
        self,
        evidence_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> bool:
        deleted = self.store.delete(evidence_id, scope=scope)
        if deleted:
            mark_stale = getattr(
                self.state_object_catalog, "mark_derived_stale", None)
            if callable(mark_stale):
                try:
                    mark_stale(evidence_id)
                except KeyError:
                    pass
        return deleted

    def lineage(
        self,
        evidence_id: str,
        *,
        scope: StorageAccessScope | None = None,
    ) -> tuple[ArtifactRef, ...]:
        return self.store.lineage(evidence_id, scope=scope)

    def _register_evidence(self, ref: ArtifactRef) -> None:
        manifest = artifact_manifest(
            ref,
            workspace_id=str(
                ref.metadata.get("workspace_id") or ref.project_id),
        )
        put = getattr(self.state_object_catalog, "put", None)
        if manifest is None or not callable(put):
            return
        put(replace(manifest, object_kind=StateObjectKind.EVIDENCE))


__all__ = ["LocalEvidenceStore"]
