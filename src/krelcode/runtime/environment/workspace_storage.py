"""Logical Workspace View resolution and cross-backend materialization."""

from __future__ import annotations

import hashlib
import shutil
import tarfile
import time
from pathlib import Path
from typing import Mapping

from ...contracts.workspace_layers import (
    WorkspaceLayerRef,
    WorkspaceSnapshotManifest,
)
from ...contracts.workspace_storage import (
    WorkspaceBackendKind,
    WorkspaceMaterializationResult,
    WorkspaceStorageCapabilities,
    WorkspaceView,
    workspace_view_digest,
)
from ...contracts.storage_scope import StorageAccessScope


class WorkspaceMaterializationError(RuntimeError):
    pass


class LocalWorkspaceViewResolver:
    def __init__(
        self,
        workspace_store: object,
        *,
        object_store: object | None = None,
        shared_filesystem: object | None = None,
    ) -> None:
        self.workspace_store = workspace_store
        self.object_store = object_store
        self.shared_filesystem = shared_filesystem

    def resolve(
        self,
        workspace_id: str,
        *,
        generation: int = 0,
    ) -> WorkspaceView:
        get = getattr(self.workspace_store, "get", None)
        if not callable(get):
            raise KeyError("WorkspaceStore 不支持 get")
        workspace = get(workspace_id)
        if workspace is None:
            raise KeyError(f"未知 Workspace: {workspace_id}")
        continuation = getattr(workspace, "latest_continuation", None)
        raw_layers = getattr(continuation, "workspace_layers", {}) if (
            continuation is not None) else {}
        if not isinstance(raw_layers, Mapping):
            raw_layers = {}
        base = _layer(raw_layers.get("base_layer"))
        writable = _layer(raw_layers.get("writable_layer"))
        raw_shared_layers = raw_layers.get("shared_layers", ())
        if not isinstance(raw_shared_layers, (list, tuple)):
            raw_shared_layers = ()
        shared = tuple(
            WorkspaceLayerRef.from_mapping(item)
            for item in raw_shared_layers
            if isinstance(item, Mapping)
        )
        root_uri = (
            str(getattr(continuation, "snapshot_path", "") or "")
            if continuation is not None else ""
        ) or f"workspace://{workspace_id}"
        snapshot_manifest = None
        if raw_layers.get("snapshot_id"):
            try:
                snapshot_manifest = WorkspaceSnapshotManifest.from_mapping(
                    raw_layers)
            except (TypeError, ValueError):
                snapshot_manifest = None
        return WorkspaceView(
            workspace_id=workspace_id,
            generation=max(
                int(getattr(workspace, "generation", 0) or 0),
                int(generation or 0),
            ),
            root_uri=root_uri,
            base_layer=base,
            shared_layers=shared,
            writable_layer=writable,
            snapshot_manifest=snapshot_manifest,
            backend_capabilities={
                "object_storage": self.object_store is not None,
                "shared_filesystem": self.shared_filesystem is not None,
            },
            metadata={
                "workspace_status": str(getattr(workspace, "status", "")),
                "tenant_id": str(getattr(workspace, "tenant_id", "")),
                "principal_id": str(
                    getattr(workspace, "owner_principal_id", "")),
                "project_id": str(getattr(workspace, "project_id", "")),
            },
        )


class LocalWorkspaceMaterializer:
    def __init__(
        self,
        *,
        object_store: object | None = None,
        shared_filesystem: object | None = None,
        shared_cache: object | None = None,
    ) -> None:
        self.object_store = object_store
        self.shared_filesystem = shared_filesystem
        self.shared_cache = shared_cache
        self._metrics = {
            "layer_materialize_ms": 0.0,
            "layer_materialize_bytes": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "layer_digest_verifications": 0,
            "workspace_restore_integrity_failures": 0,
            "hydration_failure_count": 0,
        }

    async def materialize(
        self,
        view: WorkspaceView,
        destination: str,
        *,
        cache: object | None = None,
    ) -> WorkspaceMaterializationResult:
        started = time.perf_counter()
        target = Path(destination)
        target.mkdir(parents=True, exist_ok=True)
        read_scope = _workspace_cache_scope(view)
        layers = [
            item for item in (
                view.base_layer,
                *view.shared_layers,
                view.writable_layer,
            ) if item is not None
        ]
        materialized: list[str] = []
        bytes_materialized = 0
        cache_hits = 0
        cache_misses_before = self._metrics["cache_misses"]
        warnings: list[str] = []
        for layer in layers:
            try:
                copied, hits = await self._materialize_layer(
                    layer,
                    target,
                    cache=cache or self.shared_cache,
                    scope=read_scope,
                )
            except Exception as exc:
                self._metrics["hydration_failure_count"] += 1
                self._metrics["layer_materialize_ms"] += (
                    time.perf_counter() - started) * 1000.0
                raise WorkspaceMaterializationError(
                    f"{layer.layer_id}: {type(exc).__name__}: {exc}"
                ) from exc
            materialized.append(layer.layer_id)
            bytes_materialized += copied
            cache_hits += hits
        digest = _tree_digest(target)
        self._metrics["layer_materialize_ms"] += (
            time.perf_counter() - started) * 1000.0
        self._metrics["layer_materialize_bytes"] += bytes_materialized
        self._metrics["cache_hits"] += cache_hits
        cache_attempts = cache_hits + (
            self._metrics["cache_misses"] - cache_misses_before)
        if cache_attempts:
            self._metrics["shared_layer_hit_rate"] = (
                cache_hits / cache_attempts)
        return WorkspaceMaterializationResult(
            workspace_id=view.workspace_id,
            root_path=str(target),
            generation=view.generation,
            layers_materialized=tuple(materialized),
            bytes_materialized=bytes_materialized,
            cache_hits=cache_hits,
            duration_ms=(time.perf_counter() - started) * 1000.0,
            digest=digest,
            warnings=tuple(warnings),
            metadata={
                "view_digest": workspace_view_digest(view),
                "metrics": self.metrics(),
            },
        )

    async def _materialize_layer(
        self,
        layer: WorkspaceLayerRef,
        target: Path,
        *,
        cache: object | None,
        scope: StorageAccessScope | None,
    ) -> tuple[int, int]:
        if layer.uri.startswith("object://"):
            key = layer.uri.removeprefix("object://")
            data, hit = await self._load_remote_layer(
                key,
                layer.digest,
                cache,
                layer=layer,
                reader=self.object_store,
                backend_name="Object storage adapter",
                scope=scope,
            )
            _merge_bytes(data, target, layer)
            return len(data), 1 if hit else 0
        if layer.uri.startswith("shared-fs://"):
            key = layer.uri.removeprefix("shared-fs://")
            data, hit = await self._load_remote_layer(
                key,
                layer.digest,
                cache,
                layer=layer,
                reader=self.shared_filesystem,
                backend_name="Shared filesystem adapter",
                scope=scope,
            )
            _merge_bytes(data, target, layer)
            return len(data), 1 if hit else 0
        source = (
            Path(layer.uri.removeprefix("file://"))
            if layer.uri.startswith("file://")
            else Path(layer.uri)
        )
        if source.is_file():
            self._verify_tree_digest(source, layer.digest)
            target.mkdir(parents=True, exist_ok=True)
            destination = target / source.name
            shutil.copy2(source, destination)
            return source.stat().st_size, 0
        if not source.is_dir():
            raise FileNotFoundError(source)
        self._verify_tree_digest(source, layer.digest)
        copied = 0
        for path in source.rglob("*"):
            if path.is_symlink():
                continue
            relative = path.relative_to(source)
            destination = target / relative
            if path.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            elif path.is_file():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, destination)
                copied += path.stat().st_size
        return copied, 0

    async def _load_remote_layer(
        self,
        key: str,
        digest: str,
        cache: object | None,
        *,
        layer: WorkspaceLayerRef,
        reader: object | None,
        backend_name: str,
        scope: StorageAccessScope | None,
    ) -> tuple[bytes, bool]:
        if cache is not None and digest:
            get_by_digest = getattr(cache, "get_by_digest", None)
            if callable(get_by_digest):
                entry = get_by_digest(digest, scope=scope)
                if entry is not None:
                    data = Path(entry.path).read_bytes()
                    self._verify_bytes_digest(data, digest, key)
                    return data, True
                self._metrics["cache_misses"] += 1
        if reader is None:
            raise RuntimeError(f"{backend_name} unavailable")
        read = getattr(reader, "read", None)
        if not callable(read):
            raise RuntimeError(f"{backend_name} lacks read")
        data = read(key)
        if hasattr(data, "__await__"):
            data = await data
        if not isinstance(data, bytes):
            data = bytes(data)
        self._verify_bytes_digest(data, digest, key)
        if cache is not None and digest:
            put = getattr(cache, "put", None)
            if callable(put):
                try:
                    put(
                        tool="workspace-object",
                        version="",
                        platform="",
                        architecture="",
                        data=data,
                        tenant_id=str(
                            layer.metadata.get("tenant_id") or ""),
                        project_id=str(
                            layer.metadata.get("project_id") or ""),
                        metadata={
                            "digest": digest,
                            "object_key": key,
                            "tenant_id": str(
                                layer.metadata.get("tenant_id") or ""),
                            "project_id": str(
                                layer.metadata.get("project_id") or ""),
                        },
                    )
                except Exception:
                    pass
        return data, False

    def _verify_bytes_digest(
        self,
        data: bytes,
        digest: str,
        key: str,
    ) -> None:
        if not digest:
            return
        self._metrics["layer_digest_verifications"] += 1
        if hashlib.sha256(data).hexdigest() == digest:
            return
        self._metrics["workspace_restore_integrity_failures"] += 1
        raise RuntimeError(f"layer digest mismatch: {key}")

    def _verify_tree_digest(self, source: Path, digest: str) -> None:
        if not digest:
            return
        self._metrics["layer_digest_verifications"] += 1
        if _tree_digest(source) == digest:
            return
        self._metrics["workspace_restore_integrity_failures"] += 1
        raise RuntimeError(f"layer digest mismatch: {source}")

    def metrics(self) -> dict[str, float]:
        return dict(self._metrics)


def _workspace_cache_scope(view: WorkspaceView) -> StorageAccessScope:
    layers = (
        view.base_layer,
        *view.shared_layers,
        view.writable_layer,
    )
    layer_metadata = tuple(
        dict(item.metadata)
        for item in layers
        if item is not None
    )
    tenant_id = str(
        view.metadata.get("tenant_id")
        or next((
            item.get("tenant_id")
            for item in layer_metadata
            if item.get("tenant_id")
        ), "")
        or ""
    )
    project_id = str(
        view.metadata.get("project_id")
        or next((
            item.get("project_id")
            for item in layer_metadata
            if item.get("project_id")
        ), "")
        or ""
    )
    strict = bool(view.metadata.get("strict_storage_scope", False))
    return StorageAccessScope(
        tenant_id=tenant_id,
        project_id=project_id,
        strict=strict,
        required_fields=("tenant_id", "project_id") if strict else (),
    )


def _layer(value: object) -> WorkspaceLayerRef | None:
    if not isinstance(value, Mapping):
        return None
    try:
        return WorkspaceLayerRef.from_mapping(value)
    except (TypeError, ValueError):
        return None


def _merge_bytes(
    data: bytes,
    target: Path,
    layer: WorkspaceLayerRef,
) -> None:
    archive_format = str(layer.metadata.get("archive_format") or "")
    if archive_format in {"tar", "tar.gz", "tgz"}:
        archive = target.parent / f".{target.name}.layer.tar"
        archive.write_bytes(data)
        try:
            with tarfile.open(archive, "r:*") as handle:
                handle.extractall(target, filter="data")
        finally:
            archive.unlink(missing_ok=True)
        return
    filename = _safe_relative_path(
        str(layer.metadata.get("filename") or "layer.bin"))
    destination = target / filename
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)


def _tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    if not path.exists():
        return ""
    paths = (path,) if path.is_file() else sorted(path.rglob("*"))
    for item in paths:
        if item.is_symlink():
            continue
        if item.is_dir():
            digest.update(f"D:{item.relative_to(path)}\n".encode())
        elif item.is_file():
            digest.update(f"F:{item.relative_to(path)}\n".encode())
            with item.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
    return digest.hexdigest()


def _safe_relative_path(value: str) -> Path:
    relative = Path(str(value or ""))
    if (
        not relative.parts
        or relative.is_absolute()
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise WorkspaceMaterializationError(
            f"非法 Layer 目标路径: {value}")
    return relative


__all__ = [
    "LocalWorkspaceMaterializer",
    "LocalWorkspaceViewResolver",
    "WorkspaceMaterializationError",
]
