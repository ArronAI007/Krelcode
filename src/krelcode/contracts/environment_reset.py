"""External-state isolation and reset contracts for comparable evaluation."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


class ExternalResourceKind(str, Enum):
    DATABASE = "database"
    MESSAGE_QUEUE = "message_queue"
    OBJECT_STORAGE = "object_storage"
    BROWSER_PROFILE = "browser_profile"
    API_STUB = "api_stub"
    CUSTOM = "custom"


@dataclass(frozen=True)
class ExternalStateResetPolicy:
    resource_id: str
    kind: ExternalResourceKind | str
    provider: str = ""
    isolation_scope: Mapping[str, object] = field(default_factory=dict)
    reset_snapshot_ref: str = ""
    verify_query: Mapping[str, object] = field(default_factory=dict)
    cleanup_required: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("resource_id", "provider", "reset_snapshot_ref"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.resource_id:
            raise ValueError("ExternalStateResetPolicy.resource_id 不能为空")
        object.__setattr__(self, "kind", ExternalResourceKind(self.kind))
        object.__setattr__(
            self,
            "isolation_scope",
            MappingProxyType(dict(self.isolation_scope)),
        )
        object.__setattr__(
            self, "verify_query", MappingProxyType(dict(self.verify_query)))
        object.__setattr__(
            self, "cleanup_required", bool(self.cleanup_required))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "resource_id": self.resource_id,
            "kind": ExternalResourceKind(self.kind).value,
            "provider": self.provider,
            "isolation_scope": dict(self.isolation_scope),
            "reset_snapshot_ref": self.reset_snapshot_ref,
            "verify_query": dict(self.verify_query),
            "cleanup_required": self.cleanup_required,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "ExternalStateResetPolicy":
        return cls(
            resource_id=str(raw.get("resource_id") or ""),
            kind=str(raw.get("kind") or ExternalResourceKind.CUSTOM.value),
            provider=str(raw.get("provider") or ""),
            isolation_scope=_mapping(raw.get("isolation_scope")),
            reset_snapshot_ref=str(raw.get("reset_snapshot_ref") or ""),
            verify_query=_mapping(raw.get("verify_query")),
            cleanup_required=bool(raw.get("cleanup_required", True)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class ExternalStateResetResult:
    resource_id: str
    success: bool
    reset_at: float = field(default_factory=time.time)
    evidence: Mapping[str, object] = field(default_factory=dict)
    error: str = ""
    cleanup_done: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "resource_id", str(self.resource_id or "").strip())
        object.__setattr__(self, "success", bool(self.success))
        object.__setattr__(
            self, "reset_at", max(0.0, float(self.reset_at)))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))
        object.__setattr__(self, "error", str(self.error or "").strip())
        object.__setattr__(
            self, "cleanup_done", bool(self.cleanup_done))

    def to_dict(self) -> dict[str, object]:
        return {
            "resource_id": self.resource_id,
            "success": self.success,
            "reset_at": self.reset_at,
            "evidence": dict(self.evidence),
            "error": self.error,
            "cleanup_done": self.cleanup_done,
        }


class ExternalStateResetPort(Protocol):
    async def reset(
        self,
        policy: ExternalStateResetPolicy,
        *,
        rollout_id: str,
        branch_id: str = "",
    ) -> ExternalStateResetResult: ...

    async def cleanup(
        self,
        policy: ExternalStateResetPolicy,
        *,
        rollout_id: str,
        branch_id: str = "",
    ) -> ExternalStateResetResult: ...


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = [
    "ExternalResourceKind",
    "ExternalStateResetPolicy",
    "ExternalStateResetPort",
    "ExternalStateResetResult",
]
