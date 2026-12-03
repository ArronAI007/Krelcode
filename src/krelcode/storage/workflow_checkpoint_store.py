"""Durable host-local workflow node checkpoint binding store."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping

from krelcode.contracts.runtime_state import RuntimeCheckpointRef
from ..contracts.workflow_checkpoint import (
    WorkflowNodeCheckpointBinding,
)


class WorkflowCheckpointBindingStoreError(RuntimeError):
    pass


class LocalWorkflowCheckpointBindingStore:
    VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._bindings: dict[str, WorkflowNodeCheckpointBinding] = {}
        self._load()

    def bind(
        self,
        binding: WorkflowNodeCheckpointBinding,
        checkpoint: RuntimeCheckpointRef,
    ) -> WorkflowNodeCheckpointBinding:
        runtime_task_id = binding.runtime_task_id or binding.task_id
        if checkpoint.task_id and checkpoint.task_id != runtime_task_id:
            raise ValueError("Checkpoint task 与 Workflow binding 不匹配")
        if checkpoint.checkpoint_id != binding.checkpoint_id:
            raise ValueError("Checkpoint ID 与 Workflow binding 不匹配")
        with self._serialized():
            existing = self._for_node_unlocked(
                binding.task_id,
                binding.node_id,
                binding.plan_revision_id,
            )
            if existing is not None:
                if existing != binding:
                    raise ValueError(
                        "Workflow node revision 已绑定到其他 checkpoint")
                return existing
            self._bindings[binding.binding_id] = binding
            self._save()
            return binding

    def get(
        self,
        binding_id: str,
    ) -> WorkflowNodeCheckpointBinding | None:
        with self._serialized():
            return self._bindings.get(str(binding_id or ""))

    def for_node(
        self,
        task_id: str,
        node_id: str,
        plan_revision_id: str = "",
    ) -> WorkflowNodeCheckpointBinding | None:
        with self._serialized():
            return self._for_node_unlocked(
                task_id, node_id, plan_revision_id)

    def _for_node_unlocked(
        self,
        task_id: str,
        node_id: str,
        plan_revision_id: str = "",
    ) -> WorkflowNodeCheckpointBinding | None:
        candidates = [
            item for item in self._bindings.values()
            if item.task_id == str(task_id)
            and item.node_id == str(node_id)
            and (
                not plan_revision_id
                or item.plan_revision_id == str(plan_revision_id)
            )
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: item.created_at)

    @contextmanager
    def _serialized(self) -> Iterator[None]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            descriptor = os.open(
                lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                try:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                except (ImportError, OSError):
                    pass
                self._load()
                yield
            finally:
                try:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                os.close(descriptor)

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._bindings = {}
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkflowCheckpointBindingStoreError(
                f"读取 Workflow Checkpoint Binding Store 失败: {exc}"
            ) from exc
        if not isinstance(raw, Mapping) or raw.get("version") != self.VERSION:
            raise WorkflowCheckpointBindingStoreError(
                "Workflow Checkpoint Binding Store 版本不兼容")
        values = raw.get("bindings")
        self._bindings = {}
        if isinstance(values, list):
            for item in values:
                if not isinstance(item, Mapping):
                    continue
                binding = WorkflowNodeCheckpointBinding.from_mapping(item)
                self._bindings[binding.binding_id] = binding

    def _save(self) -> None:
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": self.VERSION,
                    "bindings": [
                        binding.to_dict()
                        for binding in sorted(
                            self._bindings.values(),
                            key=lambda item: item.binding_id,
                        )
                    ],
                    "updated_at": time.time(),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


__all__ = [
    "LocalWorkflowCheckpointBindingStore",
    "WorkflowCheckpointBindingStoreError",
]
