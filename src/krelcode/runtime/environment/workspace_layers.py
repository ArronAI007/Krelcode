"""Workspace layer capabilities, copying and snapshot manifests."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Mapping

from ...contracts.environment import EnvironmentInstance
from ...contracts.workspace_layers import (
    WorkspaceBackendCapabilities,
    WorkspaceCopyStrategy,
    WorkspaceLayerRef,
    WorkspaceLayerType,
    WorkspaceSnapshotManifest,
)


def local_workspace_capabilities() -> WorkspaceBackendCapabilities:
    return WorkspaceBackendCapabilities(
        backend="local-filesystem",
        supports_reflink=(
            hasattr(os, "clonefile")
            or sys.platform.startswith("linux")
        ),
        supports_overlay_mount=False,
        supports_git_worktree=shutil.which("git") is not None,
        supports_readonly_shared_layer=True,
        supported_platforms=(sys.platform,),
    )


def workspace_layer_metadata(
    source_root: Path,
    workspace_root: Path,
    *,
    shared_layer_paths: tuple[str, ...] = (),
    copy_strategy: WorkspaceCopyStrategy | str = (
        WorkspaceCopyStrategy.COPY),
) -> dict[str, object]:
    source = Path(source_root).resolve()
    writable = Path(workspace_root).resolve()
    same_workspace = source == writable
    base_commit = _git_commit(source)
    # Local, non-isolated environments use the source workspace in place.
    # Hashing the same tree twice here scans .git, caches and virtualenvs before
    # every first token. Explicit snapshots still compute and verify digests.
    base_digest = (
        "" if same_workspace
        else _tree_digest(source) if source.is_dir()
        else ""
    )
    base = WorkspaceLayerRef(
        layer_id=(
            f"git:{base_commit}" if base_commit
            else "base:local" if same_workspace
            else f"base:{base_digest[:24]}"
        ),
        layer_type=WorkspaceLayerType.BASE,
        backend="git" if base_commit else "local-filesystem",
        uri=str(source),
        version=base_commit,
        digest=base_digest,
        read_only=True,
        metadata={"git_commit": base_commit},
    )
    shared: list[WorkspaceLayerRef] = []
    for raw in shared_layer_paths:
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            continue
        digest = _tree_digest(path)
        shared.append(WorkspaceLayerRef(
            layer_id=f"shared:{digest[:24]}",
            layer_type=WorkspaceLayerType.SHARED,
            backend="local-filesystem",
            uri=str(path),
            digest=digest,
            read_only=True,
            metadata={"shared_layer": True},
        ))
    writable_ref = WorkspaceLayerRef(
        layer_id=f"writable:{writable.name}",
        layer_type=WorkspaceLayerType.WRITABLE,
        backend="local-filesystem",
        uri=str(writable),
        digest=(
            "" if same_workspace
            else _tree_digest(writable) if writable.exists()
            else ""
        ),
        read_only=False,
        metadata={"copy_strategy": WorkspaceCopyStrategy(
            copy_strategy).value},
    )
    return {
        "base_layer": base.to_dict(),
        "shared_layers": [item.to_dict() for item in shared],
        "writable_layer": writable_ref.to_dict(),
        "copy_strategy": WorkspaceCopyStrategy(copy_strategy).value,
    }


def build_workspace_snapshot_manifest(
    instance: EnvironmentInstance,
    *,
    snapshot_id: str,
    writable_path: Path,
    workspace_digest: str,
    size_bytes: int,
    object_count: int,
    copy_strategy: WorkspaceCopyStrategy | str,
    capabilities: WorkspaceBackendCapabilities | None = None,
) -> WorkspaceSnapshotManifest:
    raw_layers = instance.metadata.get("workspace_layers")
    layers = raw_layers if isinstance(raw_layers, Mapping) else {}
    base_raw = layers.get("base_layer")
    if isinstance(base_raw, Mapping):
        base = WorkspaceLayerRef.from_mapping(base_raw)
    else:
        base = WorkspaceLayerRef(
            layer_id=f"base:{workspace_digest[:24] or 'empty'}",
            layer_type=WorkspaceLayerType.BASE,
            backend="local-filesystem",
            uri=str(instance.workspace_root),
            digest=workspace_digest,
            read_only=True,
        )
    raw_shared_layers = layers.get("shared_layers")
    shared = tuple(
        WorkspaceLayerRef.from_mapping(item)
        for item in (
            raw_shared_layers
            if isinstance(raw_shared_layers, list) else ()
        )
        if isinstance(item, Mapping)
    )
    writable = WorkspaceLayerRef(
        layer_id=f"writable:{snapshot_id}",
        layer_type=WorkspaceLayerType.WRITABLE,
        backend="local-filesystem",
        uri=str(Path(writable_path).resolve()),
        digest=_tree_digest(Path(writable_path)),
        read_only=True,
        parent_layer_id=base.layer_id,
        object_count=object_count,
        size_bytes=size_bytes,
        metadata={
            "copy_strategy": WorkspaceCopyStrategy(copy_strategy).value,
            "snapshot": True,
        },
    )
    return WorkspaceSnapshotManifest(
        snapshot_id=snapshot_id,
        base_layer=base,
        shared_layers=shared,
        writable_layer=writable,
        parent_snapshot_id=(
            instance.snapshot_refs[-1].snapshot_id
            if instance.snapshot_refs else ""),
        workspace_manifest_digest=workspace_digest,
        environment_contract_digest=instance.contract_digest,
        backend_capabilities=capabilities,
    )


def clone_tree(
    source: Path,
    target: Path,
    *,
    strategy: WorkspaceCopyStrategy | str,
    ignore_names: tuple[str, ...] = (),
    ignore_path: Callable[[Path], bool] | None = None,
) -> tuple[WorkspaceCopyStrategy, int, int]:
    source = Path(source)
    target = Path(target)
    resolved = WorkspaceCopyStrategy(strategy)
    if target.exists():
        raise FileExistsError(target)
    total_bytes = _tree_size(source)
    if resolved is WorkspaceCopyStrategy.GIT_WORKTREE:
        _create_git_worktree(source, target)
        return resolved, 0, total_bytes
    if resolved is WorkspaceCopyStrategy.REFLINK:
        try:
            _reflink_tree(
                source,
                target,
                ignore_names=ignore_names,
                ignore_path=ignore_path,
            )
            return resolved, 0, total_bytes
        except (OSError, RuntimeError):
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
    _copy_tree(
        source,
        target,
        ignore_names=ignore_names,
        ignore_path=ignore_path,
    )
    return WorkspaceCopyStrategy.COPY, total_bytes, 0


def verify_snapshot_layers(
    manifest: WorkspaceSnapshotManifest,
    *,
    verify_base: bool = False,
    verify_shared: bool = True,
) -> list[str]:
    errors: list[str] = []
    if manifest.writable_layer.uri:
        path = Path(manifest.writable_layer.uri)
        if not path.exists():
            errors.append("writable layer missing")
        elif manifest.writable_layer.digest and _tree_digest(
            path
        ) != manifest.writable_layer.digest:
            errors.append("writable layer digest mismatch")
    layers = list(manifest.shared_layers)
    if verify_base:
        layers.append(manifest.base_layer)
    for layer in layers:
        layer_type = WorkspaceLayerType(layer.layer_type)
        if not verify_shared and layer_type is not WorkspaceLayerType.BASE:
            continue
        path = Path(layer.uri)
        if not path.exists():
            errors.append(f"{layer_type.value} layer missing")
        elif layer.digest and _tree_digest(path) != layer.digest:
            errors.append(
                f"{layer_type.value} layer digest mismatch")
    return errors


def _create_git_worktree(source: Path, target: Path) -> None:
    commit = _git_commit(source)
    if not commit:
        raise RuntimeError("source is not a git repository")
    target.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["git", "-C", str(source), "worktree", "add", "--detach",
         str(target), commit],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git worktree failed")


def _reflink_tree(
    source: Path,
    target: Path,
    *,
    ignore_names: tuple[str, ...] = (),
    ignore_path: Callable[[Path], bool] | None = None,
) -> None:
    if source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        _reflink_file(source, target)
        return
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if ignore_path is not None and ignore_path(path):
            continue
        if any(part in ignore_names for part in relative.parts):
            continue
        destination = target / relative
        if path.is_symlink():
            raise OSError("symlink not supported by reflink clone")
        if path.is_dir():
            destination.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            destination.parent.mkdir(parents=True, exist_ok=True)
            _reflink_file(path, destination)


def _reflink_file(source: Path, target: Path) -> None:
    clonefile = getattr(os, "clonefile", None)
    if callable(clonefile):
        clonefile(str(source), str(target))
        return
    if not sys.platform.startswith("linux"):
        raise OSError("reflink unavailable")
    import fcntl

    with source.open("rb") as input_handle, target.open("wb") as output_handle:
        fcntl.ioctl(
            output_handle.fileno(),
            0x40049409,
            input_handle.fileno(),
        )


def _copy_tree(
    source: Path,
    target: Path,
    *,
    ignore_names: tuple[str, ...] = (),
    ignore_path: Callable[[Path], bool] | None = None,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(
            source,
            target,
            symlinks=False,
            ignore_dangling_symlinks=True,
            ignore=lambda directory, names: {
                name for name in names
                if (
                    name in ignore_names
                    or (
                        ignore_path is not None
                        and ignore_path(Path(directory) / name)
                    )
                )
            },
        )
    else:
        shutil.copy2(source, target)


def _git_commit(path: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _tree_size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(
        item.stat().st_size for item in path.rglob("*")
        if item.is_file() and not item.is_symlink()
    )


def _tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    paths = (path,) if path.is_file() else sorted(path.rglob("*"))
    for item in paths:
        if item.is_symlink():
            continue
        if item.is_dir():
            digest.update(f"D:{item.relative_to(path)}\n".encode())
            continue
        if item.is_file():
            digest.update(f"F:{item.relative_to(path)}\n".encode())
            with item.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
    return digest.hexdigest()


__all__ = [
    "build_workspace_snapshot_manifest",
    "clone_tree",
    "local_workspace_capabilities",
    "verify_snapshot_layers",
    "workspace_layer_metadata",
]
