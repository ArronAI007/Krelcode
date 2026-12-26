"""Durable Feishu Gateway stream cursors and pending user-input bindings."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

FEISHU_GATEWAY_STATE_VERSION = 1


@dataclass(frozen=True)
class FeishuStreamCheckpoint:
    task_id: str
    binding_key: str
    cursor: int = 0
    terminal: bool = False
    last_error: str = ""
    updated_at: float = 0.0


@dataclass(frozen=True)
class PendingUserInput:
    thread_key: str
    task_id: str
    request_id: str
    prompt: str = ""
    options: tuple[str, ...] = ()
    allow_free_text: bool = True
    created_at: float = 0.0


class FeishuGatewayStateStore:
    """Small atomic JSON store; authoritative task state remains in Runtime."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._tasks: dict[str, dict[str, object]] = {}
        self._pending: dict[str, list[dict[str, object]]] = {}
        self._load()

    @staticmethod
    def stream_key(task_id: str, binding_key: str) -> str:
        return f"{task_id}\x1f{binding_key}"

    def checkpoint(
        self,
        task_id: str,
        binding_key: str,
    ) -> FeishuStreamCheckpoint:
        key = self.stream_key(task_id, binding_key)
        with self._lock:
            raw = self._tasks.get(key, {})
            return FeishuStreamCheckpoint(
                task_id=task_id,
                binding_key=binding_key,
                cursor=_int(raw.get("cursor")),
                terminal=bool(raw.get("terminal", False)),
                last_error=str(raw.get("last_error") or ""),
                updated_at=_float(raw.get("updated_at")),
            )

    def record_cursor(
        self,
        task_id: str,
        binding_key: str,
        cursor: int,
        *,
        terminal: bool = False,
        last_error: str = "",
    ) -> FeishuStreamCheckpoint:
        key = self.stream_key(task_id, binding_key)
        with self._lock:
            current = self._tasks.get(key, {})
            value = {
                **current,
                "task_id": task_id,
                "binding_key": binding_key,
                "cursor": max(
                    _int(current.get("cursor")), max(0, int(cursor))),
                "terminal": bool(
                    current.get("terminal", False) or terminal),
                "last_error": str(last_error),
                "updated_at": time.time(),
            }
            self._tasks[key] = value
            self._persist()
            return self.checkpoint(task_id, binding_key)

    def add_pending_user_input(
        self,
        *,
        thread_key: str,
        task_id: str,
        request_id: str,
        prompt: str = "",
        options: tuple[str, ...] = (),
        allow_free_text: bool = True,
    ) -> None:
        if not thread_key or not request_id:
            return
        with self._lock:
            values = self._pending.setdefault(thread_key, [])
            if any(
                    str(item.get("request_id") or "") == request_id
                    for item in values):
                return
            values.append({
                "task_id": str(task_id or ""),
                "request_id": str(request_id),
                "prompt": str(prompt or ""),
                "options": [str(item) for item in options],
                "allow_free_text": bool(allow_free_text),
                "created_at": time.time(),
            })
            self._persist()

    def pending_user_input(self, thread_key: str) -> Optional[PendingUserInput]:
        with self._lock:
            values = self._pending.get(thread_key) or []
            if not values:
                return None
            raw = values[0]
            return PendingUserInput(
                thread_key=thread_key,
                task_id=str(raw.get("task_id") or ""),
                request_id=str(raw.get("request_id") or ""),
                prompt=str(raw.get("prompt") or ""),
                options=_strings(raw.get("options")),
                allow_free_text=bool(raw.get("allow_free_text", True)),
                created_at=_float(raw.get("created_at")),
            )

    def remove_pending_user_input(
        self,
        thread_key: str,
        request_id: str,
    ) -> None:
        with self._lock:
            values = self._pending.get(thread_key)
            if not values:
                return
            remaining = [
                item for item in values
                if str(item.get("request_id") or "") != request_id
            ]
            if remaining:
                self._pending[thread_key] = remaining
            else:
                self._pending.pop(thread_key, None)
            self._persist()

    def clear_pending_user_inputs(self, thread_key: str) -> None:
        with self._lock:
            if self._pending.pop(thread_key, None) is not None:
                self._persist()

    def snapshot(self) -> Mapping[str, object]:
        with self._lock:
            return {
                "schema_version": FEISHU_GATEWAY_STATE_VERSION,
                "tasks": {
                    key: dict(value)
                    for key, value in self._tasks.items()
                },
                "pending_user_inputs": {
                    key: [dict(item) for item in values]
                    for key, values in self._pending.items()
                },
            }

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return
        if not isinstance(raw, Mapping):
            return
        tasks = raw.get("tasks")
        if isinstance(tasks, Mapping):
            self._tasks = {
                str(key): dict(value)
                for key, value in tasks.items()
                if isinstance(value, Mapping)
            }
        pending = raw.get("pending_user_inputs")
        if isinstance(pending, Mapping):
            self._pending = {
                str(key): [dict(item) for item in values]
                for key, values in pending.items()
                if isinstance(values, list)
                and all(isinstance(item, Mapping) for item in values)
            }

    def _persist(self) -> None:
        payload = dict(self.snapshot())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(
            self.path.suffix + f".tmp-{os.getpid()}")
        temporary.write_text(json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ), encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value)
    return ()


def _int(value: object) -> int:
    try:
        return int(str(value)) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


def _float(value: object) -> float:
    try:
        return float(str(value)) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "FEISHU_GATEWAY_STATE_VERSION",
    "FeishuGatewayStateStore",
    "FeishuStreamCheckpoint",
    "PendingUserInput",
]
