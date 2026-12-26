"""Transfer Environment Artifacts and Evidence before cleanup."""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Iterator, Optional

from krelcode.contracts.artifact import ArtifactProvenance, ArtifactRef, ArtifactStorePort
from krelcode.contracts.environment import EnvironmentInstance
from krelcode.contracts.environment_runtime import ArtifactTransferPolicy
from krelcode.core.secret_guard import classify_secret_path


class EnvironmentArtifactTransferError(RuntimeError):
    pass


class EnvironmentArtifactTransfer:
    def __init__(
        self,
        store: Optional[ArtifactStorePort],
        *,
        evidence_store: object | None = None,
    ) -> None:
        self.store = store
        self.evidence_store = evidence_store

    async def transfer(
        self,
        instance: EnvironmentInstance,
        *,
        task_id: str = "",
        session_id: str = "",
        actor: str = "",
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        retention_class: str = "task",
        workspace_id: str = "",
        workspace_generation: int = 0,
        snapshot_id: str = "",
        checkpoint_id: str = "",
        execution_epoch: int = 0,
        fence_token: str = "",
        input_refs: tuple[str, ...] = (),
        policy: ArtifactTransferPolicy | None = None,
    ) -> tuple[ArtifactRef, ...]:
        resolved = policy or ArtifactTransferPolicy()
        root = Path(instance.workspace_root)
        files = tuple(_artifact_files(root, resolved))
        if (
            resolved.required
            and files
            and self.store is None
            and self.evidence_store is None
        ):
            raise EnvironmentArtifactTransferError(
                "Environment 需要 Artifact Transfer，但未配置 ArtifactStore")
        output: list[ArtifactRef] = []
        for path in files:
            if classify_secret_path(path, root) is not None:
                continue
            size = path.stat().st_size
            if size > resolved.max_file_bytes:
                raise EnvironmentArtifactTransferError(
                    f"Artifact 超过转存上限: {path} ({size})")
            data = path.read_bytes()
            relative = path.relative_to(root).as_posix()
            area = relative.split("/", 1)[0]
            media_type = (
                mimetypes.guess_type(path.name)[0]
                or "application/octet-stream"
            )
            selected_store = (
                self.evidence_store
                if area == "evidence" and self.evidence_store is not None
                else self.store
            )
            provenance = ArtifactProvenance(
                source_task_id=task_id or instance.task_id,
                source_workspace_id=workspace_id,
                workspace_generation=workspace_generation,
                snapshot_id=snapshot_id,
                checkpoint_id=checkpoint_id,
                execution_epoch=execution_epoch,
                fence_token=fence_token,
                agent_id=actor,
                input_refs=input_refs,
            )
            put = getattr(selected_store, "put", None)
            if callable(put):
                if (
                    area == "evidence"
                    and self.evidence_store is not None
                    and callable(put)
                ):
                    ref = put(
                        data,
                        media_type=media_type,
                        name=relative,
                        evidence_type="workspace_evidence",
                        creator=actor,
                        source="environment",
                        session_id=session_id,
                        task_id=task_id or instance.task_id,
                        tenant_id=tenant_id,
                        principal_id=principal_id,
                        project_id=project_id,
                        retention_class=retention_class,
                        provenance=provenance,
                        metadata={
                            "environment_id": instance.instance_id,
                            "environment_backend": instance.backend,
                            "workspace_id": workspace_id,
                            "workspace_relative_path": relative,
                            "workspace_manifest": (
                                relative == resolved.manifest_filename),
                        },
                    )
                else:
                    ref = put(
                        data,
                        media_type=media_type,
                        name=relative,
                        creator=actor,
                        source="environment",
                        session_id=session_id,
                        task_id=task_id or instance.task_id,
                        permission_scope="task",
                        tenant_id=tenant_id,
                        principal_id=principal_id,
                        project_id=project_id,
                        retention_class=retention_class,
                        provenance=provenance,
                        metadata={
                            "environment_id": instance.instance_id,
                            "environment_backend": instance.backend,
                            "workspace_id": workspace_id,
                            "workspace_relative_path": relative,
                            "workspace_area": area,
                            "workspace_manifest": (
                                relative == resolved.manifest_filename),
                        },
                    )
                output.append(ref)
        return tuple(output)


def _artifact_files(
    root: Path,
    policy: ArtifactTransferPolicy,
) -> Iterator[Path]:
    for directory in policy.source_directories:
        base = root / directory
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_symlink():
                continue
            if path.is_file():
                yield path
    manifest = root / policy.manifest_filename
    if policy.include_manifest and manifest.is_file() and not manifest.is_symlink():
        yield manifest


__all__ = [
    "EnvironmentArtifactTransfer",
    "EnvironmentArtifactTransferError",
]
