"""Transfer Environment Artifacts and Evidence before cleanup."""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Iterator, Optional

from ...contracts.artifact import ArtifactRef, ArtifactStorePort
from ...contracts.environment import EnvironmentInstance
from ...contracts.environment_runtime import ArtifactTransferPolicy
from ...core.secret_guard import classify_secret_path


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
                        metadata={
                            "environment_id": instance.instance_id,
                            "environment_backend": instance.backend,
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
                        metadata={
                            "environment_id": instance.instance_id,
                            "environment_backend": instance.backend,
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
