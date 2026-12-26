"""Local implementation of the task Workspace object contract."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Mapping, Optional, Sequence

from krelcode.contracts.workspace import (
    WorkspaceArea,
    WorkspaceManifest,
    WorkspaceObject,
    WorkspaceObjectStatus,
    WorkspaceRetention,
    WorkspaceStorePort,
)


class WorkspaceStoreError(RuntimeError):
    """Base error for local Workspace persistence."""


class WorkspaceObjectNotFound(WorkspaceStoreError, KeyError):
    """The requested logical Workspace object does not exist."""


class WorkspacePathError(WorkspaceStoreError, ValueError):
    """A Workspace path escapes its declared area."""


class LocalWorkspaceStore(WorkspaceStorePort):
    """Filesystem-backed Workspace with logical object manifests.

    Directories distinguish ownership and retention.  Metadata is written
    separately so callers can query the Workspace without trusting file names
    or walking the entire tree.
    """

    def __init__(self, root: Path) -> None:
        self._root = Path(root).resolve()
        self._objects = self._root / "_objects"
        self._index_path = self._root / "_index" / "objects.jsonl"
        self._lock = threading.RLock()
        self._root.mkdir(parents=True, exist_ok=True)
        self._objects.mkdir(parents=True, exist_ok=True)
        self._index_path.parent.mkdir(parents=True, exist_ok=True)
        if not self._index_path.exists():
            self._rebuild_index()
        for area in WorkspaceArea:
            (self._root / area.value).mkdir(parents=True, exist_ok=True)

    @property
    def root(self) -> Path:
        return self._root

    def put(
        self,
        area: WorkspaceArea | str,
        path: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        creator: str = "",
        source: str = "",
        session_id: str = "",
        task_id: str = "",
        permission_scope: str = "task",
        status: WorkspaceObjectStatus | str = WorkspaceObjectStatus.DRAFT,
        retention: WorkspaceRetention | str = WorkspaceRetention.TASK,
        expires_at: float | None = None,
        artifact_id: str = "",
        metadata: Optional[Mapping[str, object]] = None,
    ) -> WorkspaceObject:
        selected_area = WorkspaceArea(area)
        relative, target = self._resolve_path(
            selected_area,
            path,
            task_id=task_id,
            session_id=session_id,
        )
        payload = bytes(data)
        digest = hashlib.sha256(payload).hexdigest()
        object_id = _object_id(
            selected_area, relative, task_id=task_id, session_id=session_id)
        with self._lock:
            previous = self._load_record(object_id)
            now = time.time()
            record = WorkspaceObject(
                object_id=object_id,
                area=selected_area,
                path=relative,
                content_type=content_type,
                creator=creator,
                source=source,
                version=(previous.version + 1 if previous is not None else 1),
                permission_scope=permission_scope,
                session_id=session_id,
                task_id=task_id,
                status=status,
                retention=retention,
                digest=digest,
                size=len(payload),
                created_at=(
                    previous.created_at if previous is not None else now),
                updated_at=now,
                expires_at=expires_at,
                artifact_id=artifact_id,
                metadata=dict(metadata or {}),
            )
            _atomic_write_bytes(target, payload)
            _atomic_write_json(self._record_path(object_id), record.to_dict())
            self._append_index(record)
            return record

    def read(self, object_id: str) -> bytes:
        with self._lock:
            record = self.stat(object_id)
            path = self._object_path(record)
            try:
                return path.read_bytes()
            except FileNotFoundError as exc:
                raise WorkspaceObjectNotFound(object_id) from exc

    def read_range(
        self,
        object_id: str,
        *,
        offset: int = 0,
        length: int = 65_536,
    ) -> bytes:
        start = max(0, int(offset))
        size = max(0, int(length))
        with self._lock:
            record = self.stat(object_id)
            path = self._object_path(record)
            try:
                with open(path, "rb") as handle:
                    handle.seek(start)
                    return handle.read(size)
            except FileNotFoundError as exc:
                raise WorkspaceObjectNotFound(object_id) from exc

    def stat(self, object_id: str) -> WorkspaceObject:
        record = self._load_record(object_id)
        if record is None:
            raise WorkspaceObjectNotFound(object_id)
        return record

    def list_objects(
        self,
        *,
        area: WorkspaceArea | str | None = None,
        task_id: str = "",
        session_id: str = "",
        include_archived: bool = False,
        limit: int = 1_000,
    ) -> Sequence[WorkspaceObject]:
        if limit < 1:
            return ()
        selected = WorkspaceArea(area) if area is not None else None
        records = [
            item for item in self._records()
            if (selected is None or item.area == selected)
            and (not task_id or item.task_id == task_id)
            and (not session_id or item.session_id == session_id)
            and (
                include_archived
                or item.status is not WorkspaceObjectStatus.ARCHIVED
            )
        ]
        records.sort(
            key=lambda item: (item.updated_at, item.object_id),
            reverse=True,
        )
        return tuple(records[:int(limit)])

    def search(
        self,
        query: str,
        *,
        area: WorkspaceArea | str | None = None,
        task_id: str = "",
        session_id: str = "",
        limit: int = 50,
    ) -> Sequence[WorkspaceObject]:
        needle = " ".join(str(query or "").split()).casefold()
        if not needle or limit < 1:
            return ()
        matches: list[WorkspaceObject] = []
        for record in self.list_objects(
            area=area,
            task_id=task_id,
            session_id=session_id,
            limit=max(int(limit) * 10, int(limit)),
        ):
            haystack = " ".join((
                record.path,
                record.content_type,
                record.creator,
                record.source,
                record.artifact_id,
                json.dumps(
                    dict(record.metadata),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ),
                self._text_excerpt(record),
            )).casefold()
            if needle in haystack:
                matches.append(record)
                if len(matches) >= int(limit):
                    break
        return tuple(matches)

    def archive(self, object_id: str) -> WorkspaceObject:
        with self._lock:
            record = self.stat(object_id)
            archived = WorkspaceObject.from_dict({
                **record.to_dict(),
                "status": WorkspaceObjectStatus.ARCHIVED.value,
                "updated_at": time.time(),
            })
            _atomic_write_json(
                self._record_path(object_id), archived.to_dict())
            self._append_index(archived)
            return archived

    def delete(self, object_id: str) -> bool:
        with self._lock:
            record = self._load_record(object_id)
            if record is None:
                return False
            deleted = False
            for path in (
                self._object_path(record),
                self._record_path(object_id),
            ):
                try:
                    path.unlink()
                    deleted = True
                except FileNotFoundError:
                    continue
            if deleted:
                self._append_index_delete(object_id)
            return deleted

    def manifest(
        self,
        *,
        task_id: str = "",
        session_id: str = "",
    ) -> WorkspaceManifest:
        objects = self.list_objects(
            task_id=task_id,
            session_id=session_id,
            include_archived=True,
            limit=100_000,
        )
        return WorkspaceManifest(
            workspace_id=_workspace_id(self._root),
            objects=tuple(sorted(
                objects,
                key=lambda item: (
                    WorkspaceArea(item.area).value, item.path, item.object_id),
            )),
            generated_at=time.time(),
        )

    def _resolve_path(
        self,
        area: WorkspaceArea,
        path: str,
        *,
        task_id: str = "",
        session_id: str = "",
    ) -> tuple[str, Path]:
        candidate = Path(str(path or ""))
        if (
            not candidate.parts
            or candidate.is_absolute()
            or any(part in {"", ".", ".."} for part in candidate.parts)
        ):
            raise WorkspacePathError(f"非法 Workspace 路径: {path}")
        area_root = (self._root / area.value).resolve()
        scope_root = (
            area_root / _scope_id(task_id=task_id, session_id=session_id)
        ).resolve(strict=False)
        if not scope_root.is_relative_to(area_root):
            raise WorkspacePathError(f"Workspace scope 路径越界: {path}")
        target = (scope_root / candidate).resolve(strict=False)
        if not target.is_relative_to(scope_root):
            raise WorkspacePathError(f"Workspace 路径越界: {path}")
        return candidate.as_posix(), target

    def _object_path(self, record: WorkspaceObject) -> Path:
        _, path = self._resolve_path(
            WorkspaceArea(record.area),
            record.path,
            task_id=record.task_id,
            session_id=record.session_id,
        )
        return path

    def _record_path(self, object_id: str) -> Path:
        return self._objects / f"{_safe_object_id(object_id)}.json"

    def _load_record(self, object_id: str) -> WorkspaceObject | None:
        path = self._record_path(object_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, Mapping):
            return None
        try:
            record = WorkspaceObject.from_dict(raw)
        except (TypeError, ValueError):
            return None
        return record if record.object_id == object_id else None

    def _records(self) -> tuple[WorkspaceObject, ...]:
        indexed = self._indexed_records()
        if indexed is not None:
            return indexed
        records: list[WorkspaceObject] = []
        for path in self._objects.glob("*.json"):
            record = self._load_record(path.stem)
            if record is not None:
                records.append(record)
        return tuple(records)

    def _indexed_records(self) -> tuple[WorkspaceObject, ...] | None:
        if not self._index_path.is_file():
            return None
        latest: dict[str, WorkspaceObject | None] = {}
        try:
            lines = self._index_path.read_text(
                encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        for line in lines:
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(raw, Mapping):
                continue
            object_id = str(raw.get("object_id") or "")
            if not object_id:
                continue
            if raw.get("deleted") is True:
                latest[object_id] = None
                continue
            try:
                latest[object_id] = WorkspaceObject.from_dict(raw)
            except (TypeError, ValueError):
                continue
        return tuple(
            item for item in latest.values() if item is not None)

    def _append_index(self, record: WorkspaceObject) -> None:
        self._append_index_record(record.to_dict())

    def _append_index_delete(self, object_id: str) -> None:
        self._append_index_record({
            "object_id": object_id,
            "deleted": True,
            "updated_at": time.time(),
        })

    def _append_index_record(self, record: Mapping[str, object]) -> None:
        self._index_path.parent.mkdir(parents=True, exist_ok=True)
        with self._index_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(
                record,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _rebuild_index(self) -> None:
        records: list[WorkspaceObject] = []
        for path in self._objects.glob("*.json"):
            record = self._load_record_from_path(path)
            if record is not None:
                records.append(record)
        temporary = self._index_path.with_suffix(".jsonl.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(
                    record.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(self._index_path)

    def _load_record_from_path(
        self,
        path: Path,
    ) -> WorkspaceObject | None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, Mapping):
            return None
        try:
            return WorkspaceObject.from_dict(raw)
        except (TypeError, ValueError):
            return None

    def _text_excerpt(self, record: WorkspaceObject) -> str:
        if not (
            record.content_type.startswith("text/")
            or record.content_type.endswith(("+json", "+xml"))
            or record.content_type in {"application/json", "application/xml"}
        ):
            return ""
        try:
            return self.read_range(
                record.object_id, offset=0, length=65_536,
            ).decode("utf-8", errors="replace")
        except OSError:
            return ""


def _object_id(
    area: WorkspaceArea,
    path: str,
    *,
    task_id: str,
    session_id: str,
) -> str:
    scope = (
        f"task:{task_id}" if task_id
        else f"session:{session_id}" if session_id
        else "workspace"
    )
    digest = hashlib.sha256(
        f"{scope}\0{area.value}\0{path}".encode("utf-8")).hexdigest()
    return f"ws-{digest[:24]}"


def _scope_id(*, task_id: str, session_id: str) -> str:
    raw = (
        f"task-{task_id}" if task_id
        else f"session-{session_id}" if session_id
        else "shared"
    )
    safe = "".join(
        char if char.isalnum() or char in {"-", "_"} else "_"
        for char in raw
    )
    return safe[:120] or "shared"


def _workspace_id(root: Path) -> str:
    return f"workspace-{hashlib.sha256(str(root).encode()).hexdigest()[:16]}"


def _safe_object_id(value: str) -> str:
    text = str(value or "").strip()
    if not text or any(
        char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
        for char in text
    ):
        raise WorkspaceObjectNotFound(value)
    return text


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(temporary, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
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


__all__ = [
    "LocalWorkspaceStore",
    "WorkspaceObjectNotFound",
    "WorkspacePathError",
    "WorkspaceStoreError",
]
