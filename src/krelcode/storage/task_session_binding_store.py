"""Persistent authorized Task-to-Session bindings."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator, Mapping

from ..contracts.task_session_binding import (
    TaskSessionBinding,
    TaskSessionBindingDecision,
    TaskSessionBindingStatus,
)
from ..core.durable_files import atomic_write_text


class TaskSessionBindingStoreError(RuntimeError):
    pass


class LocalTaskSessionBindingStore:
    """Host-local durable implementation of TaskSessionBindingStorePort."""

    VERSION = 1

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._bindings: dict[str, TaskSessionBinding] = {}
        self._task_binding: dict[str, str] = {}
        self._lock = threading.RLock()
        self._reload()

    def bind(self, binding: TaskSessionBinding) -> TaskSessionBinding:
        if not binding.authority_verified:
            raise ValueError(
                "TaskSessionBinding.authority_verified 必须为 true")
        with self._file_lock():
            self._reload()
            with self._lock:
                existing = self._bindings.get(binding.binding_id)
                if existing is not None:
                    if existing != binding:
                        raise ValueError("TaskSessionBinding 内容冲突")
                    return existing
                active_id = self._task_binding.get(binding.task_id)
                active = self._bindings.get(active_id or "")
                if (
                    active is not None
                    and active.status() is TaskSessionBindingStatus.ACTIVE
                ):
                    raise ValueError("Task 已有 active Session binding")
                self._bindings[binding.binding_id] = binding
                self._task_binding[binding.task_id] = binding.binding_id
                stored = binding
            self._save()
            return stored

    def get(self, binding_id: str) -> TaskSessionBinding | None:
        self._reload()
        with self._lock:
            return self._bindings.get(str(binding_id))

    def for_task(self, task_id: str) -> TaskSessionBinding | None:
        self._reload()
        with self._lock:
            binding_id = self._task_binding.get(str(task_id))
            return self._bindings.get(binding_id or "")

    def revoke(
        self,
        binding_id: str,
        *,
        actor_id: str,
        reason: str,
        revoked_at: float | None = None,
    ) -> TaskSessionBinding:
        with self._file_lock():
            self._reload()
            with self._lock:
                binding = self._bindings.get(str(binding_id))
                if binding is None:
                    raise KeyError(binding_id)
                revoked = replace(
                    binding,
                    revoked_at=(
                        time.time()
                        if revoked_at is None else float(revoked_at)
                    ),
                    metadata={
                        **dict(binding.metadata),
                        "revoked_by": str(actor_id),
                        "revocation_reason": str(reason),
                    },
                )
                self._bindings[revoked.binding_id] = revoked
            self._save()
            return revoked

    def verify(
        self,
        *,
        binding_id: str,
        task_id: str,
        session_id: str,
        tenant_id: str,
        principal_id: str,
        task_state_digest: str = "",
        checkpoint_id: str = "",
        workspace_id: str = "",
        environment_id: str = "",
        now: float | None = None,
    ) -> TaskSessionBindingDecision:
        self._reload()
        with self._lock:
            binding = self._bindings.get(str(binding_id))
            if binding is None:
                return TaskSessionBindingDecision(
                    allowed=False, reasons=("binding 不存在",))
            reasons: list[str] = []
            status = binding.status(now=now)
            if status is not TaskSessionBindingStatus.ACTIVE:
                reasons.append(f"binding status={status.value}")
            for name, actual, expected in (
                ("task", task_id, binding.task_id),
                ("session", session_id, binding.session_id),
                ("tenant", tenant_id or "local", binding.tenant_id),
                ("principal", principal_id, binding.principal_id),
            ):
                if str(actual) != expected:
                    reasons.append(f"{name} scope 不匹配")
            if (
                binding.task_state_digest
                and task_state_digest
                and binding.task_state_digest != task_state_digest
            ):
                reasons.append("task state digest 不匹配")
            if (
                binding.checkpoint_id
                and checkpoint_id
                and binding.checkpoint_id != checkpoint_id
            ):
                reasons.append("checkpoint 不匹配")
            if (
                binding.allowed_workspace_ids
                and workspace_id not in binding.allowed_workspace_ids
            ):
                reasons.append("workspace 不在 binding scope")
            if (
                binding.allowed_environment_ids
                and environment_id not in binding.allowed_environment_ids
            ):
                reasons.append("environment 不在 binding scope")
            return TaskSessionBindingDecision(
                allowed=not reasons,
                reasons=tuple(reasons),
                binding=binding,
            )

    def _reload(self) -> None:
        if self.path is None:
            return
        with self._lock:
            self._bindings = {}
            self._task_binding = {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise TaskSessionBindingStoreError(
                f"读取 TaskSessionBinding store 失败: {exc}") from exc
        values = raw.get("bindings") if isinstance(raw, Mapping) else None
        if not isinstance(values, list):
            return
        for item in values:
            if not isinstance(item, Mapping):
                continue
            try:
                binding = TaskSessionBinding.from_mapping(item)
            except (TypeError, ValueError):
                continue
            with self._lock:
                self._bindings[binding.binding_id] = binding
                self._task_binding[binding.task_id] = binding.binding_id

    def _save(self) -> None:
        if self.path is None:
            return
        with self._lock:
            bindings = sorted(
                self._bindings.values(),
                key=lambda item: (item.task_id, item.bound_at, item.binding_id),
            )
            payload = json.dumps(
                {
                    "version": self.VERSION,
                    "bindings": [item.to_dict() for item in bindings],
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n"
        atomic_write_text(self.path, payload)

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


__all__ = [
    "LocalTaskSessionBindingStore",
    "TaskSessionBindingStoreError",
]
