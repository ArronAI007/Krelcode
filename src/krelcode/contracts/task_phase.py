"""Optional durable Task kind/version and phase checkpoint."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Sequence


def _mapping(value: object) -> Mapping[str, object]:
    return MappingProxyType(
        dict(value) if isinstance(value, Mapping) else {})


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


class TaskPhaseStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"
    SLEEPING = "sleeping"
    COMPLETING = "completing"
    TERMINAL = "terminal"


@dataclass(frozen=True)
class TaskPhaseDescriptor:
    """Stable task kind plus the phase entry point used after restart."""

    kind: str
    version: int
    phase: str
    status: TaskPhaseStatus | str = TaskPhaseStatus.PENDING
    session_id: str = ""
    parent_task_id: str = ""
    input: Mapping[str, object] = field(default_factory=dict)
    checkpoint: Mapping[str, object] = field(default_factory=dict)
    next_phase: str = ""
    wake_at: float | None = None
    dependency_task_ids: tuple[str, ...] = ()
    join_policy: str = ""
    output: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "kind", "phase", "next_phase", "join_policy",
            "session_id", "parent_task_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.kind:
            raise ValueError("TaskPhaseDescriptor.kind 不能为空")
        if not self.phase:
            raise ValueError("TaskPhaseDescriptor.phase 不能为空")
        object.__setattr__(self, "version", max(1, int(self.version)))
        object.__setattr__(self, "status", TaskPhaseStatus(self.status))
        object.__setattr__(self, "input", _mapping(self.input))
        object.__setattr__(self, "checkpoint", _mapping(self.checkpoint))
        object.__setattr__(
            self,
            "wake_at",
            max(0.0, float(self.wake_at))
            if self.wake_at is not None else None,
        )
        object.__setattr__(
            self,
            "dependency_task_ids",
            _strings(self.dependency_task_ids),
        )
        object.__setattr__(self, "output", _mapping(self.output))
        object.__setattr__(self, "metadata", _mapping(self.metadata))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    @property
    def handler_key(self) -> tuple[str, int, str]:
        return (self.kind, self.version, self.phase)

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self._payload(include_digest=False),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    def advance(
        self,
        *,
        phase: str,
        status: TaskPhaseStatus | str,
        checkpoint: Mapping[str, object] | None = None,
        next_phase: str | None = None,
        wake_at: float | None = None,
        output: Mapping[str, object] | None = None,
    ) -> "TaskPhaseDescriptor":
        return replace(
            self,
            phase=phase,
            status=status,
            checkpoint=(
                dict(self.checkpoint)
                if checkpoint is None else dict(checkpoint)),
            next_phase=(
                self.next_phase if next_phase is None else next_phase),
            wake_at=wake_at,
            output=(
                dict(self.output) if output is None else dict(output)),
            updated_at=time.time(),
        )

    def with_join(
        self,
        *,
        dependency_task_ids: Sequence[str],
        join_policy: str,
    ) -> "TaskPhaseDescriptor":
        return replace(
            self,
            dependency_task_ids=_strings(dependency_task_ids),
            join_policy=str(join_policy or "").strip(),
            updated_at=time.time(),
        )

    def _payload(self, *, include_digest: bool) -> dict[str, object]:
        payload: dict[str, object] = {
            "kind": self.kind,
            "version": self.version,
            "phase": self.phase,
            "status": TaskPhaseStatus(self.status).value,
            "session_id": self.session_id,
            "parent_task_id": self.parent_task_id,
            "input": dict(self.input),
            "checkpoint": dict(self.checkpoint),
            "next_phase": self.next_phase,
            "wake_at": self.wake_at,
            "dependency_task_ids": list(self.dependency_task_ids),
            "join_policy": self.join_policy,
            "output": dict(self.output),
            "metadata": dict(self.metadata),
            "updated_at": self.updated_at,
        }
        if include_digest:
            payload["digest"] = self.digest
        return payload

    def to_dict(self) -> dict[str, object]:
        return self._payload(include_digest=True)

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TaskPhaseDescriptor":
        wake_at = raw.get("wake_at")
        return cls(
            kind=str(raw.get("kind") or ""),
            version=int(str(raw.get("version") or 1)),
            phase=str(raw.get("phase") or ""),
            status=str(raw.get("status") or "pending"),
            session_id=str(raw.get("session_id") or ""),
            parent_task_id=str(raw.get("parent_task_id") or ""),
            input=_mapping(raw.get("input")),
            checkpoint=_mapping(raw.get("checkpoint")),
            next_phase=str(raw.get("next_phase") or ""),
            wake_at=(
                float(str(wake_at))
                if wake_at not in (None, "") else None),
            dependency_task_ids=_strings(
                raw.get("dependency_task_ids")),
            join_policy=str(raw.get("join_policy") or ""),
            output=_mapping(raw.get("output")),
            metadata=_mapping(raw.get("metadata")),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


__all__ = ["TaskPhaseDescriptor", "TaskPhaseStatus"]
