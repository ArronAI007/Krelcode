"""Immutable evidence storage separate from deliverable artifacts."""

from __future__ import annotations

from pathlib import Path
from typing import Mapping, Sequence

from ..contracts.artifact import (
    ArtifactProvenance,
    ArtifactRef,
    ArtifactStatus,
)
from .artifact_store import LocalArtifactStore


class LocalEvidenceStore:
    def __init__(self, root: Path) -> None:
        self.store = LocalArtifactStore(root)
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
        provenance: ArtifactProvenance | Mapping[str, object] | None = None,
        version_group_id: str = "",
        previous_artifact_id: str = "",
        metadata: Mapping[str, object] | None = None,
    ) -> ArtifactRef:
        return self.store.put(
            data,
            media_type=media_type,
            name=name,
            status=ArtifactStatus.READY,
            creator=creator,
            source=source,
            session_id=session_id,
            task_id=task_id,
            permission_scope="task",
            provenance=provenance,
            version_group_id=version_group_id,
            previous_artifact_id=previous_artifact_id,
            metadata={
                **dict(metadata or {}),
                "evidence_type": str(evidence_type or ""),
                "runtime_workspace_derived": True,
            },
        )

    def get(self, evidence_id: str) -> bytes:
        return self.store.get(evidence_id)

    def stat(self, evidence_id: str) -> ArtifactRef:
        return self.store.stat(evidence_id)

    def list(self, *, limit: int = 100) -> Sequence[ArtifactRef]:
        return self.store.list(limit=limit)

    def delete(self, evidence_id: str) -> bool:
        return self.store.delete(evidence_id)

    def lineage(self, evidence_id: str) -> tuple[ArtifactRef, ...]:
        return self.store.lineage(evidence_id)


__all__ = ["LocalEvidenceStore"]
