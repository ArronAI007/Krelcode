"""Local object-storage adapter and shared-filesystem backend."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from pathlib import Path
from typing import Mapping

from krelcode.contracts.architecture import ResourceKind, ResourceRef
from krelcode.contracts.workspace_storage import WorkspaceBackendKind, WorkspaceStorageCapabilities
from krelcode.core.durable_files import atomic_write_text, fsync_directory


class WorkspaceBackendError(RuntimeError):
    pass


class LocalObjectStorageAdapter:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.blobs = self.root / "blobs"
        self.metadata = self.root / "metadata"
        self._lock = threading.RLock()
        self._uploads = 0
        self._downloads = 0
        self._upload_bytes = 0
        self._download_bytes = 0
        self._deduplicated_uploads = 0
        self._missing_reads = 0
        self._deletes = 0
        self._integrity_failures = 0
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.metadata.mkdir(parents=True, exist_ok=True)

    @property
    def capabilities(self) -> WorkspaceStorageCapabilities:
        return WorkspaceStorageCapabilities(
            backend=WorkspaceBackendKind.OBJECT_STORAGE,
            supports_range_read=True,
            supports_atomic_write=True,
            supports_versioning=False,
            supports_atomic_delete=False,
            supports_shared_concurrent_access=False,
            supports_remote_access=False,
            supports_directory_semantics=False,
            consistency_model="content_addressed",
        )

    def put_if_absent(
        self,
        key: str,
        value: object,
        *,
        digest: str,
        immutable: bool = False,
    ) -> bool:
        payload = value if isinstance(value, bytes) else str(value).encode()
        if hashlib.sha256(payload).hexdigest() != digest:
            with self._lock:
                self._integrity_failures += 1
            raise WorkspaceBackendError("对象写入 Digest 不匹配")
        path = self._blob_path(digest)
        with self._lock:
            if path.exists():
                self._deduplicated_uploads += 1
                self._save_metadata(
                    key, digest, len(payload), immutable=immutable)
                return False
            _write_bytes(path, payload)
            self._uploads += 1
            self._upload_bytes += len(payload)
            self._save_metadata(
                key, digest, len(payload), immutable=immutable)
            return True

    def write(
        self,
        key: str,
        data: bytes,
        *,
        immutable: bool = False,
    ) -> ResourceRef:
        digest = hashlib.sha256(data).hexdigest()
        existing = self._metadata_record(key)
        existing_digest = str(existing.get("digest") or "")
        existing_immutable = bool(existing.get("immutable", False))
        if existing_digest and existing_digest != digest and (
            immutable or existing_immutable
        ):
            raise WorkspaceBackendError(
                f"不可变对象已存在且内容不同: {key}")
        effective_immutable = immutable or existing_immutable
        self.put_if_absent(
            key,
            data,
            digest=digest,
            immutable=effective_immutable,
        )
        return ResourceRef(
            ref_id="",
            kind=ResourceKind.ARTIFACT,
            stable_id=digest,
            version=digest[:16],
            digest=digest,
            uri=f"object://{key}",
            storage_backend="object_storage",
            metadata={"immutable": effective_immutable},
        )

    def get(self, key: str) -> object | None:
        digest = self._metadata_digest(key)
        if not digest:
            return None
        path = self._blob_path(digest)
        try:
            payload = path.read_bytes()
        except FileNotFoundError:
            with self._lock:
                self._missing_reads += 1
            return None
        with self._lock:
            self._downloads += 1
            self._download_bytes += len(payload)
        if hashlib.sha256(payload).hexdigest() != digest:
            with self._lock:
                self._integrity_failures += 1
            raise WorkspaceBackendError(
                f"对象 Digest 不匹配: {key}")
        return payload

    async def read(self, key: str) -> bytes:
        value = self.get(key)
        if value is None:
            raise WorkspaceBackendError(f"对象不存在: {key}")
        return bytes(value) if isinstance(value, bytes) else bytes(
            str(value).encode("utf-8"))

    async def write_async(
        self,
        key: str,
        data: bytes,
        *,
        immutable: bool = False,
    ) -> ResourceRef:
        return self.write(key, data, immutable=immutable)

    def read_range(
        self,
        key: str,
        *,
        offset: int = 0,
        length: int = 65_536,
    ) -> bytes:
        data = self.get(key)
        if not isinstance(data, bytes):
            raise WorkspaceBackendError(f"对象不是 bytes: {key}")
        start = max(0, int(offset))
        return data[start:start + max(0, int(length))]

    def delete(self, key: str) -> bool:
        with self._lock:
            digest = self._metadata_digest(key)
            if not digest:
                self._missing_reads += 1
                return False
            try:
                (self.metadata / f"{_safe_key(key)}.json").unlink()
            except FileNotFoundError:
                self._missing_reads += 1
                return False
            self._remove_blob_if_unreferenced(digest)
            self._deletes += 1
            return True

    def metrics(self) -> dict[str, float]:
        with self._lock:
            return {
                "object_uploads": float(self._uploads),
                "object_downloads": float(self._downloads),
                "object_upload_bytes": float(self._upload_bytes),
                "object_download_bytes": float(self._download_bytes),
                "object_deduplicated_uploads": float(
                    self._deduplicated_uploads),
                "object_missing_reads": float(self._missing_reads),
                "object_deletes": float(self._deletes),
                "object_integrity_failures": float(
                    self._integrity_failures),
            }

    def _blob_path(self, digest: str) -> Path:
        value = str(digest or "")
        if (
            len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)
        ):
            raise WorkspaceBackendError(f"非法对象 Digest: {digest}")
        return self.blobs / value

    def _metadata_path(self, key: str) -> Path:
        return self.metadata / f"{_safe_key(key)}.json"

    def _save_metadata(
        self,
        key: str,
        digest: str,
        size: int,
        *,
        immutable: bool,
    ) -> None:
        previous_digest = self._metadata_digest(key)
        atomic_write_text(
            self._metadata_path(key),
            json.dumps({
                "key": _safe_key(key),
                "digest": digest,
                "size": size,
                "immutable": immutable,
            }, sort_keys=True) + "\n",
        )
        if previous_digest and previous_digest != digest:
            self._remove_blob_if_unreferenced(previous_digest)

    def _remove_blob_if_unreferenced(self, digest: str) -> None:
        if not digest or self._digest_referenced(digest):
            return
        try:
            self._blob_path(digest).unlink()
        except FileNotFoundError:
            pass

    def _digest_referenced(self, digest: str) -> bool:
        for path in self.metadata.glob("*.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, Mapping) and str(
                raw.get("digest") or ""
            ) == digest:
                return True
        return False

    def _metadata_digest(self, key: str) -> str:
        return str(self._metadata_record(key).get("digest") or "")

    def _metadata_record(self, key: str) -> Mapping[str, object]:
        try:
            raw = json.loads(
                self._metadata_path(key).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError):
            return {}
        return raw if isinstance(raw, Mapping) else {}


class LocalSharedFilesystemAdapter:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._reads = 0
        self._writes = 0
        self._read_bytes = 0
        self._write_bytes = 0
        self._deletes = 0

    @property
    def capabilities(self) -> WorkspaceStorageCapabilities:
        return WorkspaceStorageCapabilities(
            backend=WorkspaceBackendKind.SHARED_FILESYSTEM,
            supports_range_read=True,
            supports_atomic_write=True,
            supports_versioning=False,
            supports_atomic_delete=True,
            supports_shared_concurrent_access=True,
            supports_remote_access=True,
            supports_directory_semantics=True,
            consistency_model="shared_filesystem",
        )

    def _path(self, key: str) -> Path:
        relative = Path(str(key or ""))
        if (
            not relative.parts
            or relative.is_absolute()
            or any(part in {"", ".", ".."} for part in relative.parts)
        ):
            raise WorkspaceBackendError(f"非法 Shared FS key: {key}")
        target = (self.root / relative).resolve(strict=False)
        if not target.is_relative_to(self.root):
            raise WorkspaceBackendError(f"Shared FS key 越界: {key}")
        return target

    async def read(self, key: str) -> bytes:
        data = self._path(key).read_bytes()
        self._reads += 1
        self._read_bytes += len(data)
        return data

    async def write(
        self,
        key: str,
        data: bytes,
        *,
        immutable: bool = False,
    ) -> ResourceRef:
        path = self._path(key)
        digest = hashlib.sha256(data).hexdigest()
        if immutable and path.is_file():
            existing_digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if existing_digest != digest:
                raise WorkspaceBackendError(
                    f"Shared FS 不可变对象已存在且内容不同: {key}")
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_bytes(path, data)
        self._writes += 1
        self._write_bytes += len(data)
        return ResourceRef(
            ref_id="",
            kind=ResourceKind.ARTIFACT,
            stable_id=digest,
            version=str(path.stat().st_mtime_ns),
            digest=digest,
            uri=f"shared-fs://{key}",
            storage_backend="shared_filesystem",
            metadata={"immutable": immutable},
        )

    async def read_range(
        self,
        key: str,
        *,
        offset: int = 0,
        length: int = 65_536,
    ) -> bytes:
        with self._path(key).open("rb") as handle:
            handle.seek(max(0, int(offset)))
            data = handle.read(max(0, int(length)))
        self._reads += 1
        self._read_bytes += len(data)
        return data

    async def delete(self, key: str) -> bool:
        path = self._path(key)
        try:
            path.unlink()
            fsync_directory(path.parent)
            self._deletes += 1
            return True
        except FileNotFoundError:
            return False

    def metrics(self) -> dict[str, float]:
        return {
            "shared_fs_reads": float(self._reads),
            "shared_fs_writes": float(self._writes),
            "shared_fs_read_bytes": float(self._read_bytes),
            "shared_fs_write_bytes": float(self._write_bytes),
            "shared_fs_deletes": float(self._deletes),
        }


def _safe_key(value: str) -> str:
    text = str(value or "")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    readable = "".join(
        char if char.isalnum() or char in {"-", "_"} else "_"
        for char in text
    )[:80]
    return f"{readable or 'object'}-{digest}"


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)
    fsync_directory(path.parent)


__all__ = [
    "LocalObjectStorageAdapter",
    "LocalSharedFilesystemAdapter",
    "WorkspaceBackendError",
]
