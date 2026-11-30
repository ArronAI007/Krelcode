"""Durable monotonic execution fence store."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator, Mapping

from ..contracts.execution_fence import (
    ExecutionFence,
    ExecutionFenceStatus,
    new_fence_token,
)


class ExecutionFenceError(RuntimeError):
    pass


class FenceViolationError(ExecutionFenceError):
    pass


class LocalExecutionFenceStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._records: dict[str, ExecutionFence] = {}
        self._load()

    def acquire(
        self,
        *,
        task_id: str,
        workspace_id: str,
        owner_id: str,
        lease_id: str,
        ttl_seconds: float,
    ) -> ExecutionFence:
        with self._lock, self._file_lock():
            self._reload()
            current = self._records.get(task_id)
            epoch = (current.execution_epoch + 1) if current is not None else 1
            now = time.time()
            fence = ExecutionFence(
                task_id=task_id,
                workspace_id=workspace_id,
                execution_epoch=epoch,
                fence_token=new_fence_token(),
                owner_id=owner_id,
                lease_id=lease_id,
                issued_at=now,
                heartbeat_at=now,
                expires_at=now + max(1.0, float(ttl_seconds)),
            )
            if current is not None and current.status is ExecutionFenceStatus.ACTIVE:
                self._records[task_id] = replace(
                    current,
                    status=ExecutionFenceStatus.REVOKED,
                )
            self._records[task_id] = fence
            self._save()
            return fence

    def get(self, task_id: str) -> ExecutionFence | None:
        with self._lock:
            self._reload()
            return self._records.get(str(task_id or ""))

    def validate(
        self,
        task_id: str,
        *,
        fence_token: str,
        execution_epoch: int = 0,
        workspace_id: str = "",
        allow_expired: bool = False,
    ) -> bool:
        with self._lock:
            self._reload()
            current = self._records.get(str(task_id or ""))
            if current is None or current.status is not ExecutionFenceStatus.ACTIVE:
                return False
            if current.fence_token != str(fence_token or ""):
                return False
            if execution_epoch and current.execution_epoch != int(execution_epoch):
                return False
            if workspace_id and current.workspace_id != str(workspace_id):
                return False
            if current.expired and not allow_expired:
                return False
            return True

    def heartbeat(
        self,
        task_id: str,
        *,
        fence_token: str,
        ttl_seconds: float,
    ) -> ExecutionFence:
        with self._lock, self._file_lock():
            self._reload()
            current = self._records.get(str(task_id or ""))
            if (
                current is None
                or current.status is not ExecutionFenceStatus.ACTIVE
                or current.fence_token != str(fence_token or "")
                or current.expired
            ):
                raise FenceViolationError(
                    f"ExecutionFence 已失效: {task_id}")
            now = time.time()
            updated = replace(
                current,
                heartbeat_at=now,
                expires_at=now + max(1.0, float(ttl_seconds)),
            )
            self._records[task_id] = updated
            self._save()
            return updated

    def revoke(self, task_id: str, *, fence_token: str = "") -> bool:
        with self._lock, self._file_lock():
            self._reload()
            current = self._records.get(str(task_id or ""))
            if current is None:
                return False
            if fence_token and current.fence_token != fence_token:
                return False
            self._records[task_id] = replace(
                current,
                status=ExecutionFenceStatus.REVOKED,
            )
            self._save()
            return True

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise ExecutionFenceError(
                f"读取 ExecutionFence 索引失败: {exc}") from exc
        records = raw.get("fences") if isinstance(raw, Mapping) else None
        if not isinstance(records, list):
            return
        for item in records:
            if not isinstance(item, Mapping):
                continue
            try:
                fence = ExecutionFence.from_mapping(item)
            except (TypeError, ValueError):
                continue
            self._records[fence.task_id] = fence

    def _reload(self) -> None:
        if self.path is None:
            return
        self._records = {}
        self._load()

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        if self.path is None:
            yield
            return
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
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = json.dumps(
            {
                "version": 1,
                "fences": [
                    item.to_dict()
                    for item in sorted(
                        self._records.values(),
                        key=lambda value: value.task_id,
                    )
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ) + "\n"
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


__all__ = [
    "ExecutionFenceError",
    "FenceViolationError",
    "LocalExecutionFenceStore",
]
