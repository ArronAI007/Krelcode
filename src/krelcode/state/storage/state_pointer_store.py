"""Atomic StatePointer store linking task, event, workspace and artifacts."""

from __future__ import annotations

import json
import hashlib
import os
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator, Mapping, cast

from krelcode.contracts.state_objects import StatePointer
from krelcode.core.durable_files import atomic_write_text


class StatePointerStoreError(RuntimeError):
    pass


class LocalStatePointerStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._pointers: dict[str, StatePointer] = {}
        self._load()

    def get(self, task_id: str) -> StatePointer | None:
        with self._lock:
            return self._pointers.get(str(task_id or ""))

    def commit(self, pointer: StatePointer) -> StatePointer:
        with self._lock, self._file_lock():
            self._reload()
            return self._commit_locked(pointer)

    def _commit_locked(self, pointer: StatePointer) -> StatePointer:
        current = self._pointers.get(pointer.task_id)
        if current is not None:
            if pointer.state_sequence < current.state_sequence:
                raise StatePointerStoreError(
                    "StatePointer.state_sequence 不能回退")
            if pointer.event_cursor < current.event_cursor:
                raise StatePointerStoreError(
                    "StatePointer.event_cursor 不能回退")
        self._pointers[pointer.task_id] = pointer
        self._save()
        return pointer

    def update(
        self,
        task_id: str,
        **changes: object,
    ) -> StatePointer:
        with self._lock, self._file_lock():
            self._reload()
            current = self._pointers.get(task_id)
            if current is None:
                raise KeyError(f"未知 StatePointer: {task_id}")
            field_names = set(StatePointer.__dataclass_fields__)
            filtered = {
                str(key): value
                for key, value in changes.items()
                if str(key) in field_names
                and str(key) not in {"pointer_id", "task_id"}
            }
            return self._commit_locked(
                replace(current, **cast(Any, filtered)))

    def delete(self, task_id: str) -> bool:
        with self._lock, self._file_lock():
            self._reload()
            if self._pointers.pop(str(task_id or ""), None) is None:
                return False
            self._save()
            return True

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise StatePointerStoreError(
                f"读取 StatePointer 失败: {exc}") from exc
        pointers = raw.get("pointers") if isinstance(raw, Mapping) else None
        if not isinstance(pointers, list):
            return
        for item in pointers:
            if not isinstance(item, Mapping):
                continue
            try:
                pointer = StatePointer(
                    pointer_id=str(item.get("pointer_id") or ""),
                    task_id=str(item.get("task_id") or ""),
                    tenant_id=str(item.get("tenant_id") or ""),
                    principal_id=str(item.get("principal_id") or ""),
                    project_id=str(item.get("project_id") or ""),
                    workspace_id=str(item.get("workspace_id") or ""),
                    worker_id=str(item.get("worker_id") or ""),
                    lease_id=str(item.get("lease_id") or ""),
                    execution_epoch=int(str(
                        item.get("execution_epoch") or 0)),
                    fence_token=str(item.get("fence_token") or ""),
                    state_sequence=int(str(
                        item.get("state_sequence") or 0)),
                    event_cursor=int(str(item.get("event_cursor") or 0)),
                    commit_id=str(item.get("commit_id") or ""),
                    event_id=str(item.get("event_id") or ""),
                    event_digest=str(item.get("event_digest") or ""),
                    checkpoint_id=str(item.get("checkpoint_id") or ""),
                    workspace_generation=int(str(
                        item.get("workspace_generation") or 0)),
                    workspace_snapshot_id=str(
                        item.get("workspace_snapshot_id") or ""),
                    artifact_refs=tuple(
                        str(value) for value in _sequence(
                            item.get("artifact_refs"))),
                    evidence_refs=tuple(
                        str(value) for value in _sequence(
                            item.get("evidence_refs"))),
                    state_object_manifest_digest=str(
                        item.get("state_object_manifest_digest") or ""),
                    committed_at=float(str(
                        item.get("committed_at") or 0.0)),
                    metadata=_mapping(item.get("metadata")),
                )
            except (TypeError, ValueError):
                continue
            self._pointers[pointer.task_id] = pointer

    def _reload(self) -> None:
        self._pointers = {}
        self._load()

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        try:
            try:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            yield
        finally:
            try:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            os.close(descriptor)

    def _save(self) -> None:
        atomic_write_text(self.path, json.dumps({
            "version": 1,
            "pointers": [
                item.to_dict()
                for item in sorted(
                    self._pointers.values(),
                    key=lambda value: value.committed_at,
                )
            ],
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n")


def _sequence(value: object) -> tuple[object, ...]:
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


class LocalPartitionedStatePointerStore:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.RLock()

    def get(self, task_id: str) -> StatePointer | None:
        path = self._path(task_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            raise StatePointerStoreError(
                f"读取 StatePointer 失败: {exc}") from exc
        pointer_raw = raw.get("pointer") if isinstance(raw, Mapping) else None
        if not isinstance(pointer_raw, Mapping):
            return None
        return _pointer_from_mapping(pointer_raw)

    def commit(self, pointer: StatePointer) -> StatePointer:
        with self._lock, self._file_lock(pointer.task_id):
            current = self.get(pointer.task_id)
            return self._commit_locked(pointer, current)

    def update(
        self,
        task_id: str,
        **changes: object,
    ) -> StatePointer:
        with self._lock, self._file_lock(task_id):
            current = self.get(task_id)
            if current is None:
                raise KeyError(f"未知 StatePointer: {task_id}")
            field_names = set(StatePointer.__dataclass_fields__)
            filtered = {
                str(key): value
                for key, value in changes.items()
                if str(key) in field_names
                and str(key) not in {"pointer_id", "task_id"}
            }
            return self._commit_locked(
                replace(current, **cast(Any, filtered)),
                current,
            )

    def delete(self, task_id: str) -> bool:
        with self._lock, self._file_lock(task_id):
            try:
                self._path(task_id).unlink()
                return True
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise StatePointerStoreError(
                    f"删除 StatePointer 失败: {exc}") from exc

    def _commit_locked(
        self,
        pointer: StatePointer,
        current: StatePointer | None,
    ) -> StatePointer:
        if current is not None:
            if pointer.state_sequence < current.state_sequence:
                raise StatePointerStoreError(
                    "StatePointer.state_sequence 不能回退")
            if pointer.event_cursor < current.event_cursor:
                raise StatePointerStoreError(
                    "StatePointer.event_cursor 不能回退")
        atomic_write_text(
            self._path(pointer.task_id),
            json.dumps({
                "version": 1,
                "pointer": pointer.to_dict(),
            }, ensure_ascii=False, sort_keys=True, default=str) + "\n",
        )
        return pointer

    def _path(self, task_id: str) -> Path:
        text = str(task_id or "")
        readable = "".join(
            char if char.isalnum() or char in {"-", "_"} else "_"
            for char in text
        )[:80]
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        return self.directory / (
            f"{readable or 'task'}-{digest}") / "pointer.json"

    @contextmanager
    def _file_lock(self, task_id: str) -> Iterator[None]:
        path = self._path(task_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = path.parent / ".lock"
        descriptor = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        try:
            try:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            yield
        finally:
            try:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            os.close(descriptor)


def _pointer_from_mapping(item: Mapping[str, object]) -> StatePointer:
    return StatePointer(
        pointer_id=str(item.get("pointer_id") or ""),
        task_id=str(item.get("task_id") or ""),
        tenant_id=str(item.get("tenant_id") or ""),
        principal_id=str(item.get("principal_id") or ""),
        project_id=str(item.get("project_id") or ""),
        workspace_id=str(item.get("workspace_id") or ""),
        worker_id=str(item.get("worker_id") or ""),
        lease_id=str(item.get("lease_id") or ""),
        execution_epoch=int(str(item.get("execution_epoch") or 0)),
        fence_token=str(item.get("fence_token") or ""),
        state_sequence=int(str(item.get("state_sequence") or 0)),
        event_cursor=int(str(item.get("event_cursor") or 0)),
        commit_id=str(item.get("commit_id") or ""),
        event_id=str(item.get("event_id") or ""),
        event_digest=str(item.get("event_digest") or ""),
        checkpoint_id=str(item.get("checkpoint_id") or ""),
        workspace_generation=int(str(
            item.get("workspace_generation") or 0)),
        workspace_snapshot_id=str(
            item.get("workspace_snapshot_id") or ""),
        artifact_refs=tuple(
            str(value) for value in _sequence(
                item.get("artifact_refs"))),
        evidence_refs=tuple(
            str(value) for value in _sequence(
                item.get("evidence_refs"))),
        state_object_manifest_digest=str(
            item.get("state_object_manifest_digest") or ""),
        committed_at=float(str(item.get("committed_at") or 0.0)),
        metadata=_mapping(item.get("metadata")),
    )


__all__ = [
    "LocalPartitionedStatePointerStore",
    "LocalStatePointerStore",
    "StatePointerStoreError",
]
