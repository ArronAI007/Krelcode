"""Per-task transactional local state storage."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Mapping

from krelcode.contracts.runtime_state import RuntimeTaskState
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.core.durable_files import atomic_write_text
from .task_state_store import (
    RuntimeStateStoreCorrupted,
    load_runtime_task_records,
    state_from_mapping,
    state_to_mapping,
    task_from_mapping,
    task_to_mapping,
)

PARTITIONED_TASK_STATE_VERSION = 1
FenceValidator = Callable[[str, int, str], tuple[bool, str]]


class PartitionedTaskStateError(RuntimeError):
    pass


class LocalPartitionedTaskStateStore:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.RLock()
        self.last_error = ""

    def load(
        self,
        task_id: str,
    ) -> tuple[RuntimeTask, RuntimeTaskState] | None:
        path = self._state_path(task_id)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeStateStoreCorrupted(
                f"partitioned task state invalid: {task_id}: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise RuntimeStateStoreCorrupted(
                f"partitioned task state is not an object: {task_id}")
        if int(str(raw.get("version") or 0)) != (
            PARTITIONED_TASK_STATE_VERSION
        ):
            raise RuntimeStateStoreCorrupted(
                f"partitioned task state version unsupported: {task_id}")
        try:
            task = task_from_mapping(raw.get("task"))
            state = state_from_mapping(raw.get("state"))
        except (TypeError, ValueError, KeyError) as exc:
            raise RuntimeStateStoreCorrupted(
                f"partitioned task state content invalid: {task_id}") from exc
        if task.task_id != task_id or state.task_id != task_id:
            raise RuntimeStateStoreCorrupted(
                f"partitioned task id mismatch: {task_id}")
        return task, state

    def load_all(
        self,
    ) -> tuple[
        dict[str, RuntimeTask],
        dict[str, RuntimeTaskState],
        int,
    ]:
        tasks: dict[str, RuntimeTask] = {}
        states: dict[str, RuntimeTaskState] = {}
        maximum = 0
        if not self.directory.is_dir():
            return tasks, states, 1
        for path in sorted(self.directory.glob("*/state.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeStateStoreCorrupted(
                    f"partitioned task state invalid: {path}: {exc}") from exc
            if not isinstance(raw, Mapping):
                raise RuntimeStateStoreCorrupted(
                    f"partitioned task state is not an object: {path}")
            if int(str(raw.get("version") or 0)) != (
                PARTITIONED_TASK_STATE_VERSION
            ):
                raise RuntimeStateStoreCorrupted(
                    f"partitioned task state version unsupported: {path}")
            try:
                task = task_from_mapping(raw.get("task"))
                state = state_from_mapping(raw.get("state"))
            except (TypeError, ValueError, KeyError) as exc:
                raise RuntimeStateStoreCorrupted(
                    f"partitioned task state content invalid: {path}") from exc
            if task.task_id != state.task_id:
                raise RuntimeStateStoreCorrupted(
                    f"partitioned task id mismatch: {path}")
            tasks[task.task_id] = task
            states[state.task_id] = state
            maximum = max(maximum, _task_number(task.task_id))
        return tasks, states, maximum + 1

    def compare_and_commit(
        self,
        task_id: str,
        *,
        expected_sequence: int,
        task: RuntimeTask,
        state: RuntimeTaskState,
        execution_epoch: int = 0,
        fence_token: str = "",
    ) -> bool:
        return self.commit(
            task_id=task_id,
            expected_sequence=expected_sequence,
            task=task,
            state=state,
            execution_epoch=execution_epoch,
            fence_token=fence_token,
        ) == ""

    def commit(
        self,
        *,
        task_id: str,
        expected_sequence: int,
        task: RuntimeTask,
        state: RuntimeTaskState,
        execution_epoch: int = 0,
        fence_token: str = "",
        owner: str = "",
        fence_validator: FenceValidator | None = None,
    ) -> str:
        safe = _safe_task_id(task_id)
        with self._task_lock(safe), self._file_lock(safe):
            try:
                current = self.load(task_id)
            except RuntimeStateStoreCorrupted as exc:
                self.last_error = f"state_store_corrupt: {exc}"
                return self.last_error
            current_sequence = (
                current[1].sequence if current is not None else 0)
            if current_sequence != max(0, int(expected_sequence)):
                self.last_error = (
                    "state_cas_conflict: "
                    f"{task_id} expected={expected_sequence} "
                    f"actual={current_sequence}"
                )
                return self.last_error
            if fence_validator is not None and not state.status.terminal:
                allowed, reason = fence_validator(
                    task_id, execution_epoch, fence_token)
                if not allowed:
                    self.last_error = (
                        "execution_fence_violation: "
                        f"{task_id}: {reason or 'fence is stale'}"
                    )
                    return self.last_error
            payload = {
                "version": PARTITIONED_TASK_STATE_VERSION,
                "task_id": task_id,
                "owner": str(owner or ""),
                "updated_at": state.updated_at,
                "task": task_to_mapping(task),
                "state": state_to_mapping(state),
            }
            try:
                atomic_write_text(
                    self._state_path(task_id),
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ) + "\n",
                )
            except (OSError, TypeError, ValueError) as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                return self.last_error
        self.last_error = ""
        return ""

    def delete(self, task_id: str, *, expected_sequence: int) -> bool:
        safe = _safe_task_id(task_id)
        with self._task_lock(safe), self._file_lock(safe):
            current = self.load(task_id)
            if current is None:
                return False
            if current[1].sequence != int(expected_sequence):
                return False
            path = self._state_path(task_id)
            try:
                path.unlink()
                return True
            except OSError:
                return False

    def import_legacy(self, path: Path) -> int:
        if not path.is_file():
            return 0
        tasks, states, _ = load_runtime_task_records(path)
        imported = 0
        for task_id, task in tasks.items():
            if self.load(task_id) is not None:
                continue
            state = states[task_id]
            error = self.commit(
                task_id=task_id,
                expected_sequence=0,
                task=task,
                state=state,
                execution_epoch=state.execution_epoch,
                fence_token=state.fence_token,
                owner="legacy-import",
            )
            if not error:
                imported += 1
        return imported

    def quarantine(self, task_id: str) -> Path | None:
        path = self._state_path(task_id)
        if not path.is_file():
            return None
        target = path.with_suffix(
            path.suffix + f".corrupt-{int(time.time())}")
        try:
            path.replace(target)
        except OSError:
            return None
        return target

    def _state_path(self, task_id: str) -> Path:
        return self.directory / _safe_task_id(task_id) / "state.json"

    def _task_lock(self, safe_task_id: str) -> threading.RLock:
        with self._locks_guard:
            return self._locks.setdefault(safe_task_id, threading.RLock())

    @contextmanager
    def _file_lock(self, safe_task_id: str) -> Iterator[None]:
        directory = self.directory / safe_task_id
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = directory / ".lock"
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


def _safe_task_id(task_id: str) -> str:
    text = str(task_id or "")
    readable = "".join(
        char if char.isalnum() or char in {"-", "_"} else "_"
        for char in text
    )[:80]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"{readable or 'task'}-{digest}"


def _task_number(task_id: str) -> int:
    suffix = str(task_id or "").rsplit("-", 1)[-1]
    return int(suffix) if suffix.isdigit() else 0


__all__ = [
    "LocalPartitionedTaskStateStore",
    "PartitionedTaskStateError",
]
