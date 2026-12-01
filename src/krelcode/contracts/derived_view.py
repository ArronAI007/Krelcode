"""Unified derived-view watermarks, read policies and evidence freshness."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class DerivedViewStatus(str, Enum):
    EMPTY = "empty"
    BUILDING = "building"
    READY = "ready"
    DEGRADED = "degraded"
    STALE = "stale"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


class DerivedViewKind(str, Enum):
    KNOWLEDGE_INDEX = "knowledge_index"
    CODE_GRAPH = "code_graph"
    MEMORY_METADATA_INDEX = "memory_metadata_index"
    CONTEXT_CACHE = "context_cache"
    CUSTOM = "custom"


class ReadConsistencyMode(str, Enum):
    AUTHORITATIVE = "authoritative"
    SNAPSHOT = "snapshot"
    DERIVED_OK = "derived_ok"
    LATEST_AVAILABLE = "latest_available"


class EvidenceAuthorityKind(str, Enum):
    CANONICAL = "canonical"
    DERIVED = "derived"
    INFERRED = "inferred"


class DerivedJobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DEAD = "dead"


@dataclass(frozen=True)
class DerivedViewWatermark:
    view_id: str
    kind: DerivedViewKind | str
    status: DerivedViewStatus | str = DerivedViewStatus.EMPTY
    generation: int = 0
    previous_generation: int = 0
    source_watermark: str = ""
    source_digest: str = ""
    builder_version: str = ""
    embedding_model_version: str = ""
    ontology_version: str = ""
    source_updated_at: float = 0.0
    indexed_at: float = 0.0
    items_indexed: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "view_id",
            "source_watermark",
            "source_digest",
            "builder_version",
            "embedding_model_version",
            "ontology_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.view_id:
            raise ValueError("DerivedViewWatermark.view_id 不能为空")
        object.__setattr__(self, "kind", DerivedViewKind(self.kind))
        object.__setattr__(self, "status", DerivedViewStatus(self.status))
        object.__setattr__(self, "generation", max(0, int(self.generation)))
        object.__setattr__(
            self,
            "previous_generation",
            max(0, int(self.previous_generation)),
        )
        object.__setattr__(
            self,
            "source_updated_at",
            max(0.0, float(self.source_updated_at)),
        )
        object.__setattr__(
            self, "indexed_at", max(0.0, float(self.indexed_at)))
        object.__setattr__(
            self, "items_indexed", max(0, int(self.items_indexed)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def index_age_ms(self) -> float:
        if self.indexed_at <= 0:
            return 0.0
        return max(0.0, (time.time() - self.indexed_at) * 1000.0)

    def is_stale(self, *, maximum_age_ms: int = 0) -> bool:
        if self.status in {
            DerivedViewStatus.DEGRADED,
            DerivedViewStatus.STALE,
            DerivedViewStatus.FAILED,
            DerivedViewStatus.BUILDING,
            DerivedViewStatus.EMPTY,
            DerivedViewStatus.ROLLED_BACK,
        }:
            return True
        return bool(
            maximum_age_ms > 0
            and self.index_age_ms > maximum_age_ms
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "view_id": self.view_id,
            "kind": DerivedViewKind(self.kind).value,
            "status": DerivedViewStatus(self.status).value,
            "generation": self.generation,
            "previous_generation": self.previous_generation,
            "source_watermark": self.source_watermark,
            "source_digest": self.source_digest,
            "builder_version": self.builder_version,
            "embedding_model_version": self.embedding_model_version,
            "ontology_version": self.ontology_version,
            "source_updated_at": self.source_updated_at,
            "indexed_at": self.indexed_at,
            "index_age_ms": round(self.index_age_ms, 4),
            "items_indexed": self.items_indexed,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class DerivedReadDecision:
    allowed: bool
    mode: ReadConsistencyMode | str
    stale: bool
    reason: str
    watermark: DerivedViewWatermark

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", ReadConsistencyMode(self.mode))
        object.__setattr__(self, "reason", str(self.reason or "").strip())

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "mode": ReadConsistencyMode(self.mode).value,
            "stale": self.stale,
            "reason": self.reason,
            "watermark": self.watermark.to_dict(),
        }


@dataclass(frozen=True)
class EvidenceFreshnessEnvelope:
    authority_kind: EvidenceAuthorityKind | str
    source_version: str = ""
    source_digest: str = ""
    source_watermark: str = ""
    view_id: str = ""
    index_generation: int = 0
    indexed_at: float = 0.0
    index_age_ms: float = 0.0
    stale: bool = False
    consistency_mode: ReadConsistencyMode | str = (
        ReadConsistencyMode.DERIVED_OK)
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "authority_kind",
            EvidenceAuthorityKind(self.authority_kind),
        )
        for name in (
            "source_version",
            "source_digest",
            "source_watermark",
            "view_id",
            "reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "index_generation",
            max(0, int(self.index_generation)),
        )
        object.__setattr__(
            self, "indexed_at", max(0.0, float(self.indexed_at)))
        object.__setattr__(
            self, "index_age_ms", max(0.0, float(self.index_age_ms)))
        object.__setattr__(
            self,
            "consistency_mode",
            ReadConsistencyMode(self.consistency_mode),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "authority_kind": EvidenceAuthorityKind(
                self.authority_kind).value,
            "source_version": self.source_version,
            "source_digest": self.source_digest,
            "source_watermark": self.source_watermark,
            "view_id": self.view_id,
            "index_generation": self.index_generation,
            "indexed_at": self.indexed_at,
            "index_age_ms": self.index_age_ms,
            "stale": self.stale,
            "consistency_mode": ReadConsistencyMode(
                self.consistency_mode).value,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DerivedViewJob:
    job_id: str
    view_id: str
    kind: DerivedViewKind | str
    source_watermark: str
    idempotency_key: str
    status: DerivedJobStatus | str = DerivedJobStatus.PENDING
    attempts: int = 0
    available_at: float = 0.0
    created_at: float = 0.0
    started_at: float = 0.0
    finished_at: float = 0.0
    last_error: str = ""
    payload: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "job_id",
            "view_id",
            "source_watermark",
            "idempotency_key",
            "last_error",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.job_id or not self.view_id or not self.idempotency_key:
            raise ValueError("DerivedViewJob 缺少 job_id/view_id/idempotency_key")
        object.__setattr__(self, "kind", DerivedViewKind(self.kind))
        object.__setattr__(self, "status", DerivedJobStatus(self.status))
        object.__setattr__(self, "attempts", max(0, int(self.attempts)))
        for name in (
            "available_at", "created_at", "started_at", "finished_at",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name) or 0.0)))
        object.__setattr__(
            self, "payload", MappingProxyType(dict(self.payload)))

    @property
    def propagation_latency_ms(self) -> float:
        if self.created_at <= 0 or self.finished_at <= 0:
            return 0.0
        return max(0.0, (self.finished_at - self.created_at) * 1000.0)

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "view_id": self.view_id,
            "kind": DerivedViewKind(self.kind).value,
            "source_watermark": self.source_watermark,
            "idempotency_key": self.idempotency_key,
            "status": DerivedJobStatus(self.status).value,
            "attempts": self.attempts,
            "available_at": self.available_at,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "propagation_latency_ms": round(
                self.propagation_latency_ms, 4),
            "last_error": self.last_error,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class DerivedViewMetrics:
    view_id: str = ""
    total_reads: int = 0
    stale_hits: int = 0
    stale_hit_rate: float = 0.0
    pending_jobs: int = 0
    failed_jobs: int = 0
    propagation_p50_ms: float = 0.0
    propagation_p95_ms: float = 0.0
    propagation_p99_ms: float = 0.0
    index_age_p95_ms: float = 0.0
    index_age_p99_ms: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "view_id": self.view_id,
            "total_reads": self.total_reads,
            "stale_hits": self.stale_hits,
            "stale_hit_rate": self.stale_hit_rate,
            "pending_jobs": self.pending_jobs,
            "failed_jobs": self.failed_jobs,
            "propagation_p50_ms": self.propagation_p50_ms,
            "propagation_p95_ms": self.propagation_p95_ms,
            "propagation_p99_ms": self.propagation_p99_ms,
            "index_age_p95_ms": self.index_age_p95_ms,
            "index_age_p99_ms": self.index_age_p99_ms,
        }


def evaluate_derived_read(
    watermark: DerivedViewWatermark,
    *,
    mode: ReadConsistencyMode | str,
    required_generation: int = 0,
    maximum_index_age_ms: int = 0,
) -> DerivedReadDecision:
    selected = ReadConsistencyMode(mode)
    stale = watermark.is_stale(maximum_age_ms=maximum_index_age_ms)
    if selected is ReadConsistencyMode.AUTHORITATIVE:
        return DerivedReadDecision(
            allowed=True,
            mode=selected,
            stale=stale,
            reason="authoritative-source-required",
            watermark=watermark,
        )
    if watermark.generation < max(0, int(required_generation)):
        return DerivedReadDecision(
            allowed=False,
            mode=selected,
            stale=True,
            reason="required-generation-not-ready",
            watermark=watermark,
        )
    if selected is ReadConsistencyMode.DERIVED_OK and stale:
        return DerivedReadDecision(
            allowed=False,
            mode=selected,
            stale=True,
            reason="derived-view-stale",
            watermark=watermark,
        )
    return DerivedReadDecision(
        allowed=True,
        mode=selected,
        stale=stale,
        reason="latest-available" if stale else "fresh",
        watermark=watermark,
    )


def evidence_freshness_envelope(
    *,
    authority_kind: EvidenceAuthorityKind | str,
    source_version: str = "",
    source_digest: str = "",
    decision: DerivedReadDecision | None = None,
    reason: str = "",
) -> EvidenceFreshnessEnvelope:
    if decision is None:
        return EvidenceFreshnessEnvelope(
            authority_kind=authority_kind,
            source_version=source_version,
            source_digest=source_digest,
            reason=reason,
        )
    watermark = decision.watermark
    return EvidenceFreshnessEnvelope(
        authority_kind=authority_kind,
        source_version=source_version,
        source_digest=source_digest or watermark.source_digest,
        source_watermark=watermark.source_watermark,
        view_id=watermark.view_id,
        index_generation=watermark.generation,
        indexed_at=watermark.indexed_at,
        index_age_ms=round(watermark.index_age_ms, 4),
        stale=decision.stale,
        consistency_mode=decision.mode,
        reason=reason or decision.reason,
    )


__all__ = [
    "DerivedReadDecision",
    "DerivedJobStatus",
    "DerivedViewJob",
    "DerivedViewKind",
    "DerivedViewMetrics",
    "DerivedViewStatus",
    "DerivedViewWatermark",
    "EvidenceAuthorityKind",
    "EvidenceFreshnessEnvelope",
    "ReadConsistencyMode",
    "evaluate_derived_read",
    "evidence_freshness_envelope",
]
