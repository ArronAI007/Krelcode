"""Immutable release candidate linked to admission and evaluation evidence."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .release_components import (
    ReleaseComponent,
    ReleaseCompatibilityReport,
)


class ReleaseCandidateStatus(str, Enum):
    PROPOSED = "proposed"
    ADMITTED = "admitted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class ReleaseCandidateRecord:
    candidate_id: str
    candidate_hash: str
    change_type: str
    target: str
    risk: str
    status: ReleaseCandidateStatus | str
    admission_status: str
    admission_release_id: str
    recommendation_status: str
    evaluation_manifest_hash: str
    runtime_release_id: str
    runtime_release_hash: str
    components: tuple[ReleaseComponent, ...]
    compatibility: ReleaseCompatibilityReport
    rollback_target_batch_id: str = ""
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        status = ReleaseCandidateStatus(self.status)
        object.__setattr__(self, "status", status)
        for name in (
            "candidate_id", "candidate_hash", "change_type", "target",
            "risk", "admission_status", "admission_release_id",
            "recommendation_status", "evaluation_manifest_hash",
            "runtime_release_id", "runtime_release_hash",
            "rollback_target_batch_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.candidate_id or not self.runtime_release_id:
            raise ValueError(
                "ReleaseCandidateRecord 缺少 candidate/runtime release")
        object.__setattr__(self, "components", tuple(self.components))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_id": self.candidate_id,
            "candidate_hash": self.candidate_hash,
            "change_type": self.change_type,
            "target": self.target,
            "risk": self.risk,
            "status": ReleaseCandidateStatus(self.status).value,
            "admission_status": self.admission_status,
            "admission_release_id": self.admission_release_id,
            "recommendation_status": self.recommendation_status,
            "evaluation_manifest_hash": self.evaluation_manifest_hash,
            "runtime_release_id": self.runtime_release_id,
            "runtime_release_hash": self.runtime_release_hash,
            "components": [item.to_dict() for item in self.components],
            "compatibility": self.compatibility.to_dict(),
            "rollback_target_batch_id": self.rollback_target_batch_id,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls, raw: Mapping[str, object]
    ) -> "ReleaseCandidateRecord":
        components = raw.get("components")
        compatibility = raw.get("compatibility")
        metadata = raw.get("metadata")
        report = compatibility if isinstance(compatibility, Mapping) else {}
        return cls(
            candidate_id=str(raw.get("candidate_id") or ""),
            candidate_hash=str(raw.get("candidate_hash") or ""),
            change_type=str(raw.get("change_type") or ""),
            target=str(raw.get("target") or ""),
            risk=str(raw.get("risk") or ""),
            status=str(raw.get("status") or "proposed"),
            admission_status=str(raw.get("admission_status") or ""),
            admission_release_id=str(
                raw.get("admission_release_id") or ""),
            recommendation_status=str(
                raw.get("recommendation_status") or ""),
            evaluation_manifest_hash=str(
                raw.get("evaluation_manifest_hash") or ""),
            runtime_release_id=str(raw.get("runtime_release_id") or ""),
            runtime_release_hash=str(
                raw.get("runtime_release_hash") or ""),
            components=tuple(
                ReleaseComponent.from_mapping(item)
                for item in components
                if isinstance(item, Mapping)
            ) if isinstance(components, list) else (),
            compatibility=ReleaseCompatibilityReport(
                passed=bool(report.get("passed", False)),
                issues=_strings(report.get("issues")),
                build_order=_strings(report.get("build_order")),
                rollback_order=_strings(report.get("rollback_order")),
            ),
            rollback_target_batch_id=str(
                raw.get("rollback_target_batch_id") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in value if str(item).strip()))


__all__ = ["ReleaseCandidateRecord", "ReleaseCandidateStatus"]
