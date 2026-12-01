"""Unified storage scope, lifecycle and cost contracts."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class StorageObjectKind(str, Enum):
    ARTIFACT = "artifact"
    EVIDENCE = "evidence"
    SNAPSHOT = "snapshot"
    WORKSPACE = "workspace"
    STATE_TIER = "state_tier"
    RESOURCE = "resource"
    CACHE = "cache"


class StorageTemperature(str, Enum):
    HOT = "hot"
    WARM = "warm"
    COLD = "cold"
    ARCHIVED = "archived"


class StorageRetentionClass(str, Enum):
    TASK = "task"
    SESSION = "session"
    PROJECT = "project"
    LONG_TERM = "long_term"
    LEGAL_HOLD = "legal_hold"


class StorageLifecycleAction(str, Enum):
    KEEP_HOT = "keep_hot"
    MOVE_WARM = "move_warm"
    ARCHIVE_COLD = "archive_cold"
    REBUILD = "rebuild"
    QUARANTINE = "quarantine"
    DELETE = "delete"


class StorageLifecycleStatus(str, Enum):
    ACTIVE = "active"
    ARCHIVED = "archived"
    QUARANTINED = "quarantined"
    DELETED = "deleted"


@dataclass(frozen=True)
class StorageScope:
    tenant_id: str = ""
    principal_id: str = ""
    project_id: str = ""
    session_id: str = ""
    task_id: str = ""

    def __post_init__(self) -> None:
        for name in (
            "tenant_id", "principal_id", "project_id", "session_id",
            "task_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())

    def to_dict(self) -> dict[str, str]:
        return {
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "project_id": self.project_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
        }


@dataclass(frozen=True)
class StorageLifecycleRecord:
    object_id: str
    object_kind: StorageObjectKind | str
    scope: StorageScope = field(default_factory=StorageScope)
    digest: str = ""
    physical_backend: str = ""
    location: str = ""
    size_bytes: int = 0
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_accessed_at: float = 0.0
    expires_at: float | None = None
    retention_class: StorageRetentionClass | str = (
        StorageRetentionClass.TASK)
    temperature: StorageTemperature | str = StorageTemperature.HOT
    status: StorageLifecycleStatus | str = StorageLifecycleStatus.ACTIVE
    terminal: bool = False
    legal_hold: bool = False
    reference_count: int = 0
    derived_from: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("object_id", "digest", "physical_backend", "location"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.object_id:
            raise ValueError("StorageLifecycleRecord.object_id 不能为空")
        object.__setattr__(
            self, "object_kind", StorageObjectKind(self.object_kind))
        object.__setattr__(
            self,
            "retention_class",
            StorageRetentionClass(self.retention_class),
        )
        object.__setattr__(
            self, "temperature", StorageTemperature(self.temperature))
        object.__setattr__(
            self, "status", StorageLifecycleStatus(self.status))
        for name in (
            "size_bytes", "reference_count",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        for name in ("created_at", "updated_at", "last_accessed_at"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        if self.expires_at is not None:
            object.__setattr__(self, "expires_at", float(self.expires_at))
        object.__setattr__(
            self,
            "derived_from",
            tuple(dict.fromkeys(
                text for item in self.derived_from
                if (text := str(item or "").strip()))),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def effective_retention_class(self) -> StorageRetentionClass:
        if self.legal_hold:
            return StorageRetentionClass.LEGAL_HOLD
        return StorageRetentionClass(self.retention_class)

    def to_dict(self) -> dict[str, object]:
        return {
            "object_id": self.object_id,
            "object_kind": StorageObjectKind(self.object_kind).value,
            "scope": self.scope.to_dict(),
            "digest": self.digest,
            "physical_backend": self.physical_backend,
            "location": self.location,
            "size_bytes": self.size_bytes,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_accessed_at": self.last_accessed_at,
            "expires_at": self.expires_at,
            "retention_class": StorageRetentionClass(
                self.retention_class).value,
            "temperature": StorageTemperature(self.temperature).value,
            "status": StorageLifecycleStatus(self.status).value,
            "terminal": self.terminal,
            "legal_hold": self.legal_hold,
            "reference_count": self.reference_count,
            "derived_from": list(self.derived_from),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "StorageLifecycleRecord":
        scope = raw.get("scope")
        metadata = raw.get("metadata")
        derived_from = raw.get("derived_from")
        return cls(
            object_id=str(raw.get("object_id") or ""),
            object_kind=str(raw.get("object_kind") or ""),
            scope=StorageScope(
                tenant_id=str(scope.get("tenant_id") or "")
                if isinstance(scope, Mapping) else "",
                principal_id=str(scope.get("principal_id") or "")
                if isinstance(scope, Mapping) else "",
                project_id=str(scope.get("project_id") or "")
                if isinstance(scope, Mapping) else "",
                session_id=str(scope.get("session_id") or "")
                if isinstance(scope, Mapping) else "",
                task_id=str(scope.get("task_id") or "")
                if isinstance(scope, Mapping) else "",
            ),
            digest=str(raw.get("digest") or ""),
            physical_backend=str(raw.get("physical_backend") or ""),
            location=str(raw.get("location") or ""),
            size_bytes=_int(raw.get("size_bytes"), 0),
            created_at=_float(raw.get("created_at"), 0.0),
            updated_at=_float(raw.get("updated_at"), 0.0),
            last_accessed_at=_float(raw.get("last_accessed_at"), 0.0),
            expires_at=(
                _float(raw.get("expires_at"), 0.0)
                if raw.get("expires_at") is not None else None
            ),
            retention_class=str(
                raw.get("retention_class")
                or StorageRetentionClass.TASK.value),
            temperature=str(
                raw.get("temperature") or StorageTemperature.HOT.value),
            status=str(
                raw.get("status") or StorageLifecycleStatus.ACTIVE.value),
            terminal=bool(raw.get("terminal", False)),
            legal_hold=bool(raw.get("legal_hold", False)),
            reference_count=_int(raw.get("reference_count"), 0),
            derived_from=tuple(
                str(item) for item in derived_from
            ) if isinstance(derived_from, list) else (),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class StorageLifecyclePolicy:
    warm_after_seconds: float = 24 * 60 * 60
    cold_after_seconds: float = 7 * 24 * 60 * 60
    task_ttl_seconds: float = 24 * 60 * 60
    session_ttl_seconds: float = 7 * 24 * 60 * 60
    project_ttl_seconds: float | None = None

    def __post_init__(self) -> None:
        for name in ("warm_after_seconds", "cold_after_seconds"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        if self.cold_after_seconds < self.warm_after_seconds:
            object.__setattr__(
                self, "cold_after_seconds", self.warm_after_seconds)
        for name in ("task_ttl_seconds", "session_ttl_seconds"):
            object.__setattr__(
                self, name, max(1.0, float(getattr(self, name))))
        if self.project_ttl_seconds is not None:
            object.__setattr__(
                self,
                "project_ttl_seconds",
                max(1.0, float(self.project_ttl_seconds)),
            )

    def retention_expiry(self, record: StorageLifecycleRecord) -> float | None:
        if record.expires_at is not None:
            return record.expires_at
        retention = record.effective_retention_class
        if retention is StorageRetentionClass.LEGAL_HOLD:
            return None
        if retention is StorageRetentionClass.TASK:
            return record.created_at + self.task_ttl_seconds
        if retention is StorageRetentionClass.SESSION:
            return record.created_at + self.session_ttl_seconds
        if (
            retention is StorageRetentionClass.PROJECT
            and self.project_ttl_seconds is not None
        ):
            return record.created_at + self.project_ttl_seconds
        return None

    def classify(
        self,
        record: StorageLifecycleRecord,
        *,
        now: float | None = None,
    ) -> StorageTemperature:
        if StorageLifecycleStatus(record.status) in {
            StorageLifecycleStatus.ARCHIVED,
            StorageLifecycleStatus.DELETED,
            StorageLifecycleStatus.QUARANTINED,
        }:
            return StorageTemperature.ARCHIVED
        if not record.terminal:
            return StorageTemperature.HOT
        current = time.time() if now is None else float(now)
        reference = record.last_accessed_at or record.updated_at or (
            record.created_at)
        age = max(0.0, current - float(reference))
        if age >= self.cold_after_seconds:
            return StorageTemperature.COLD
        if age >= self.warm_after_seconds:
            return StorageTemperature.WARM
        return StorageTemperature.HOT

    def decide(
        self,
        record: StorageLifecycleRecord,
        *,
        now: float | None = None,
    ) -> StorageLifecycleAction:
        current = time.time() if now is None else float(now)
        if record.legal_hold or (
            record.effective_retention_class
            is StorageRetentionClass.LEGAL_HOLD
        ):
            return StorageLifecycleAction.KEEP_HOT
        if (
            StorageLifecycleStatus(record.status)
            is StorageLifecycleStatus.DELETED
        ):
            return StorageLifecycleAction.KEEP_HOT
        if (
            StorageLifecycleStatus(record.status)
            is StorageLifecycleStatus.QUARANTINED
        ):
            return StorageLifecycleAction.QUARANTINE
        expiry = self.retention_expiry(record)
        if expiry is not None and current >= expiry:
            if record.reference_count > 0:
                return StorageLifecycleAction.QUARANTINE
            return StorageLifecycleAction.DELETE
        temperature = self.classify(record, now=current)
        if temperature is StorageTemperature.COLD:
            return StorageLifecycleAction.ARCHIVE_COLD
        if temperature is StorageTemperature.WARM:
            return StorageLifecycleAction.MOVE_WARM
        return StorageLifecycleAction.KEEP_HOT


@dataclass(frozen=True)
class StorageCostModel:
    storage_cost_per_gb_month: float = 0.02
    request_cost_per_1k: float = 0.0004
    restore_cost_per_gb: float = 0.01
    egress_cost_per_gb: float = 0.0
    contamination_cost: float = 1.0

    def estimate(
        self,
        *,
        size_bytes: int,
        monthly_reads: int = 0,
        restore_required: bool = False,
        contamination_risk: float = 0.0,
    ) -> "StorageCostEstimate":
        gib = max(0, int(size_bytes)) / (1024 ** 3)
        return StorageCostEstimate(
            storage_cost=round(
                gib * max(0.0, self.storage_cost_per_gb_month), 8),
            request_cost=round(
                max(0, int(monthly_reads)) / 1000.0
                * max(0.0, self.request_cost_per_1k),
                8,
            ),
            restore_cost=round(
                gib * max(0.0, self.restore_cost_per_gb)
                if restore_required else 0.0,
                8,
            ),
            expected_contamination_cost=round(
                max(0.0, float(contamination_risk))
                * max(0.0, self.contamination_cost),
                8,
            ),
        )


@dataclass(frozen=True)
class StorageCostEstimate:
    storage_cost: float = 0.0
    request_cost: float = 0.0
    restore_cost: float = 0.0
    expected_contamination_cost: float = 0.0

    @property
    def total(self) -> float:
        return (
            self.storage_cost
            + self.request_cost
            + self.restore_cost
            + self.expected_contamination_cost
        )

    def to_dict(self) -> dict[str, float]:
        return {
            "storage_cost": self.storage_cost,
            "request_cost": self.request_cost,
            "restore_cost": self.restore_cost,
            "expected_contamination_cost": (
                self.expected_contamination_cost),
            "total": self.total,
        }


@dataclass(frozen=True)
class StorageLifecycleReapResult:
    processed: int = 0
    archived: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    quarantined: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    dry_run: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "processed": self.processed,
            "archived": list(self.archived),
            "deleted": list(self.deleted),
            "quarantined": list(self.quarantined),
            "kept": list(self.kept),
            "errors": list(self.errors),
            "dry_run": self.dry_run,
        }


class StorageLifecycleEventType(str, Enum):
    RECORDED = "recorded"
    TEMPERATURE_CHANGED = "temperature_changed"
    ARCHIVED = "archived"
    RESTORED = "restored"
    DELETED = "deleted"
    QUARANTINED = "quarantined"
    ARCHIVE_HIT = "archive_hit"
    ARCHIVE_MISS = "archive_miss"
    MIGRATION_VERIFIED = "migration_verified"
    MIGRATION_FAILED = "migration_failed"
    CACHE_EVICTION = "cache_eviction"
    CONTAMINATION = "contamination"
    COST_SAMPLE = "cost_sample"


@dataclass(frozen=True)
class StorageLifecycleEvent:
    event_type: StorageLifecycleEventType | str
    object_kind: StorageObjectKind | str = StorageObjectKind.RESOURCE
    object_id: str = ""
    tenant_id: str = ""
    size_bytes: int = 0
    duration_ms: float = 0.0
    cost: float = 0.0
    count: int = 1
    event_id: str = ""
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "event_type", StorageLifecycleEventType(self.event_type))
        object.__setattr__(
            self, "object_kind", StorageObjectKind(self.object_kind))
        for name in ("object_id", "tenant_id", "event_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self,
            "event_id",
            self.event_id or f"storage-event-{uuid.uuid4().hex[:16]}",
        )
        object.__setattr__(
            self, "size_bytes", max(0, int(self.size_bytes)))
        object.__setattr__(
            self, "duration_ms", max(0.0, float(self.duration_ms)))
        object.__setattr__(self, "cost", max(0.0, float(self.cost)))
        object.__setattr__(self, "count", max(1, int(self.count)))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "event_type": StorageLifecycleEventType(self.event_type).value,
            "object_kind": StorageObjectKind(self.object_kind).value,
            "object_id": self.object_id,
            "tenant_id": self.tenant_id,
            "size_bytes": self.size_bytes,
            "duration_ms": self.duration_ms,
            "cost": self.cost,
            "count": self.count,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "StorageLifecycleEvent":
        metadata = raw.get("metadata")
        return cls(
            event_id=str(raw.get("event_id") or ""),
            event_type=str(raw.get("event_type") or ""),
            object_kind=str(
                raw.get("object_kind") or StorageObjectKind.RESOURCE.value),
            object_id=str(raw.get("object_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            size_bytes=_int(raw.get("size_bytes"), 0),
            duration_ms=_float(raw.get("duration_ms"), 0.0),
            cost=_float(raw.get("cost"), 0.0),
            count=_int(raw.get("count"), 1),
            created_at=_float(raw.get("created_at"), 0.0),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
        )


@dataclass(frozen=True)
class StorageLifecycleMetrics:
    tenant_id: str = ""
    event_counts: Mapping[str, int] = field(default_factory=dict)
    bytes_archived: int = 0
    bytes_restored: int = 0
    migration_duration_ms: float = 0.0
    restore_duration_ms: float = 0.0
    estimated_cost: float = 0.0
    archive_hits: int = 0
    archive_misses: int = 0
    contaminations: int = 0

    def to_dict(self) -> dict[str, object]:
        total_archive = self.archive_hits + self.archive_misses
        return {
            "tenant_id": self.tenant_id,
            "event_counts": dict(self.event_counts),
            "bytes_archived": self.bytes_archived,
            "bytes_restored": self.bytes_restored,
            "migration_duration_ms": self.migration_duration_ms,
            "restore_duration_ms": self.restore_duration_ms,
            "estimated_cost": self.estimated_cost,
            "archive_hit_rate": (
                self.archive_hits / total_archive
                if total_archive else 0.0),
            "archive_hits": self.archive_hits,
            "archive_misses": self.archive_misses,
            "contaminations": self.contaminations,
        }


def _int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


__all__ = [
    "StorageCostEstimate",
    "StorageCostModel",
    "StorageLifecycleAction",
    "StorageLifecycleEvent",
    "StorageLifecycleEventType",
    "StorageLifecycleMetrics",
    "StorageLifecyclePolicy",
    "StorageLifecycleRecord",
    "StorageLifecycleReapResult",
    "StorageLifecycleStatus",
    "StorageObjectKind",
    "StorageRetentionClass",
    "StorageScope",
    "StorageTemperature",
]
