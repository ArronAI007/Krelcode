"""Atomic StatePointer store linking task, event, workspace and artifacts."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, cast

from ..contracts.state_objects import StatePointer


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
        with self._lock:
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
        with self._lock:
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
            return self.commit(replace(current, **cast(Any, filtered)))

    def delete(self, task_id: str) -> bool:
        with self._lock:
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
                    execution_epoch=int(str(
                        item.get("execution_epoch") or 0)),
                    fence_token=str(item.get("fence_token") or ""),
                    state_sequence=int(str(
                        item.get("state_sequence") or 0)),
                    event_cursor=int(str(item.get("event_cursor") or 0)),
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

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps({
            "version": 1,
            "pointers": [
                item.to_dict()
                for item in sorted(
                    self._pointers.values(),
                    key=lambda value: value.committed_at,
                )
            ],
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n",
            encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


def _sequence(value: object) -> tuple[object, ...]:
    return tuple(value) if isinstance(value, (list, tuple)) else ()


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = ["LocalStatePointerStore", "StatePointerStoreError"]
