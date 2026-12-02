"""Authoritative external-object references and query results."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


class ExternalObjectState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    APPLIED = "applied"
    NOT_APPLIED = "not_applied"
    UNKNOWN = "unknown"

    @property
    def terminal(self) -> bool:
        return self in {
            ExternalObjectState.APPLIED,
            ExternalObjectState.NOT_APPLIED,
        }


@dataclass(frozen=True)
class ExternalObjectRef:
    """Stable identity of one object whose state is authoritative elsewhere."""

    system: str
    object_id: str
    object_type: str = ""
    version: str = ""
    uri: str = ""
    query_operation: str = ""
    query_arguments: Mapping[str, object] = field(default_factory=dict)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "system", "object_id", "object_type", "version", "uri",
            "query_operation",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.object_id:
            raise ValueError("ExternalObjectRef.object_id 不能为空")
        object.__setattr__(
            self,
            "query_arguments",
            MappingProxyType(dict(self.query_arguments)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "system": self.system,
            "object_id": self.object_id,
            "object_type": self.object_type,
            "version": self.version,
            "uri": self.uri,
            "query_operation": self.query_operation,
            "query_arguments": dict(self.query_arguments),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ExternalObjectRef":
        arguments = raw.get("query_arguments")
        metadata = raw.get("metadata")
        return cls(
            system=str(raw.get("system") or ""),
            object_id=str(raw.get("object_id") or ""),
            object_type=str(raw.get("object_type") or ""),
            version=str(raw.get("version") or ""),
            uri=str(raw.get("uri") or ""),
            query_operation=str(raw.get("query_operation") or ""),
            query_arguments=(
                dict(arguments) if isinstance(arguments, Mapping) else {}),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )


@dataclass(frozen=True)
class ExternalObjectObservation:
    ref: ExternalObjectRef
    state: ExternalObjectState | str = ExternalObjectState.UNKNOWN
    authoritative: bool = False
    observed_at: float = field(default_factory=time.time)
    version: str = ""
    digest: str = ""
    poll_after: float = 0.0
    deadline_at: float | None = None
    evidence: Mapping[str, object] = field(default_factory=dict)
    query_error: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "state", ExternalObjectState(self.state))
        object.__setattr__(self, "authoritative", bool(self.authoritative))
        object.__setattr__(
            self, "observed_at", max(0.0, float(self.observed_at)))
        object.__setattr__(
            self, "version", str(self.version or "").strip())
        object.__setattr__(self, "digest", str(self.digest or "").strip())
        object.__setattr__(
            self, "poll_after", max(0.0, float(self.poll_after or 0.0)))
        if self.deadline_at is not None:
            object.__setattr__(
                self, "deadline_at", float(self.deadline_at))
        object.__setattr__(
            self, "query_error", str(self.query_error or "").strip())
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    @property
    def confirmed(self) -> bool:
        return (
            self.authoritative
            and not self.query_error
            and self.state is not ExternalObjectState.UNKNOWN
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "ref": self.ref.to_dict(),
            "state": ExternalObjectState(self.state).value,
            "authoritative": self.authoritative,
            "observed_at": self.observed_at,
            "version": self.version,
            "digest": self.digest,
            "poll_after": self.poll_after,
            "deadline_at": self.deadline_at,
            "evidence": dict(self.evidence),
            "query_error": self.query_error,
            "confirmed": self.confirmed,
        }


class AuthoritativeObjectQueryPort(Protocol):
    async def query(
        self,
        ref: ExternalObjectRef,
    ) -> ExternalObjectObservation: ...


__all__ = [
    "AuthoritativeObjectQueryPort",
    "ExternalObjectObservation",
    "ExternalObjectRef",
    "ExternalObjectState",
]
