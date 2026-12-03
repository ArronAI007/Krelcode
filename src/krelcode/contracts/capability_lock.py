"""Deterministic capability identities bound to one Agent task."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


CAPABILITY_LOCK_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class CapabilityLockResource:
    kind: str
    capability_id: str
    version: str = ""
    digest: str = ""
    source: str = ""
    lifecycle: str = "active"
    endpoint: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "kind", "capability_id", "version", "digest", "source",
            "lifecycle", "endpoint",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.kind or not self.capability_id:
            raise ValueError(
                "CapabilityLockResource 缺少 kind/capability_id")
        object.__setattr__(
            self, "lifecycle", self.lifecycle or "active")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "capability_id": self.capability_id,
            "version": self.version,
            "digest": self.digest,
            "source": self.source,
            "lifecycle": self.lifecycle,
            "endpoint": self.endpoint,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "CapabilityLockResource":
        metadata = raw.get("metadata")
        return cls(
            kind=str(raw.get("kind") or ""),
            capability_id=str(raw.get("capability_id") or ""),
            version=str(raw.get("version") or ""),
            digest=str(raw.get("digest") or ""),
            source=str(raw.get("source") or ""),
            lifecycle=str(raw.get("lifecycle") or "active"),
            endpoint=str(raw.get("endpoint") or ""),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class TaskCapabilityLock:
    """One immutable dependency snapshot shared by every step of a task turn."""

    task_id: str
    turn_id: str
    session_id: str = ""
    runtime_release_id: str = ""
    runtime_release_hash: str = ""
    prompt_release_id: str = ""
    prompt_release_hash: str = ""
    provider: str = ""
    model: str = ""
    policy_version: str = ""
    resources: tuple[CapabilityLockResource, ...] = ()
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)
    schema_version: int = CAPABILITY_LOCK_SCHEMA_VERSION

    def __post_init__(self) -> None:
        for name in (
            "task_id", "turn_id", "session_id", "runtime_release_id",
            "runtime_release_hash", "prompt_release_id",
            "prompt_release_hash", "provider", "model", "policy_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id or not self.turn_id:
            raise ValueError("TaskCapabilityLock 缺少 task_id/turn_id")
        if self.schema_version != CAPABILITY_LOCK_SCHEMA_VERSION:
            raise ValueError(
                "TaskCapabilityLock schema 不兼容: "
                f"{self.schema_version}")
        object.__setattr__(
            self,
            "resources",
            tuple(sorted(
                self.resources,
                key=lambda item: (
                    item.kind,
                    item.capability_id,
                    item.version,
                    item.digest,
                ),
            )),
        )
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def digest(self) -> str:
        return _digest(self._payload())

    def _payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "runtime_release_id": self.runtime_release_id,
            "runtime_release_hash": self.runtime_release_hash,
            "prompt_release_id": self.prompt_release_id,
            "prompt_release_hash": self.prompt_release_hash,
            "provider": self.provider,
            "model": self.model,
            "policy_version": self.policy_version,
            "resources": [item.to_dict() for item in self.resources],
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    def to_dict(self) -> dict[str, object]:
        return {**self._payload(), "digest": self.digest}

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TaskCapabilityLock":
        resources_raw = raw.get("resources")
        metadata = raw.get("metadata")
        return cls(
            task_id=str(raw.get("task_id") or ""),
            turn_id=str(raw.get("turn_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            runtime_release_id=str(
                raw.get("runtime_release_id") or ""),
            runtime_release_hash=str(
                raw.get("runtime_release_hash") or ""),
            prompt_release_id=str(
                raw.get("prompt_release_id") or ""),
            prompt_release_hash=str(
                raw.get("prompt_release_hash") or ""),
            provider=str(raw.get("provider") or ""),
            model=str(raw.get("model") or ""),
            policy_version=str(raw.get("policy_version") or ""),
            resources=tuple(
                CapabilityLockResource.from_dict(item)
                for item in (
                    resources_raw
                    if isinstance(resources_raw, list) else ()
                )
                if isinstance(item, Mapping)
            ),
            created_at=float(str(raw.get("created_at") or 0.0)),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
            schema_version=int(
                str(raw.get("schema_version")
                    or CAPABILITY_LOCK_SCHEMA_VERSION)),
        )


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "CAPABILITY_LOCK_SCHEMA_VERSION",
    "CapabilityLockResource",
    "TaskCapabilityLock",
]
