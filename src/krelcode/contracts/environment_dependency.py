"""Task-scoped dependency changes and template promotion candidates."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Sequence


class DependencyPromotionStatus(str, Enum):
    TASK_ONLY = "task_only"
    CANDIDATE = "candidate"
    TEMPLATE_READY = "template_ready"
    REJECTED = "rejected"


@dataclass(frozen=True)
class DependencyDelta:
    task_id: str
    base_template_id: str = ""
    base_template_version: str = ""
    added_packages: tuple[str, ...] = ()
    removed_packages: tuple[str, ...] = ()
    system_packages: tuple[str, ...] = ()
    install_steps: tuple[str, ...] = ()
    lockfile_changes: Mapping[str, object] = field(default_factory=dict)
    cache_refs: tuple[str, ...] = ()
    install_duration_ms: int = 0
    success: bool = False
    evidence: Mapping[str, object] = field(default_factory=dict)
    promotion_status: DependencyPromotionStatus | str = (
        DependencyPromotionStatus.TASK_ONLY)
    metadata: Mapping[str, object] = field(default_factory=dict)
    recorded_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "task_id", "base_template_id", "base_template_version",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.task_id:
            raise ValueError("DependencyDelta.task_id 不能为空")
        for name in (
            "added_packages", "removed_packages", "system_packages",
            "install_steps", "cache_refs",
        ):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item).strip()
                    for item in getattr(self, name)
                    if str(item).strip()
                )),
            )
        object.__setattr__(
            self,
            "lockfile_changes",
            MappingProxyType(dict(self.lockfile_changes)),
        )
        object.__setattr__(
            self,
            "install_duration_ms",
            max(0, int(self.install_duration_ms)),
        )
        object.__setattr__(self, "success", bool(self.success))
        object.__setattr__(
            self,
            "promotion_status",
            DependencyPromotionStatus(self.promotion_status),
        )
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self, "recorded_at", max(0.0, float(self.recorded_at)))

    @property
    def signature(self) -> str:
        return _digest({
            "template": (
                self.base_template_id,
                self.base_template_version,
            ),
            "added": list(self.added_packages),
            "removed": list(self.removed_packages),
            "system": list(self.system_packages),
            "steps": list(self.install_steps),
            "lockfiles": dict(self.lockfile_changes),
        })

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "base_template_id": self.base_template_id,
            "base_template_version": self.base_template_version,
            "added_packages": list(self.added_packages),
            "removed_packages": list(self.removed_packages),
            "system_packages": list(self.system_packages),
            "install_steps": list(self.install_steps),
            "lockfile_changes": dict(self.lockfile_changes),
            "cache_refs": list(self.cache_refs),
            "install_duration_ms": self.install_duration_ms,
            "success": self.success,
            "evidence": dict(self.evidence),
            "promotion_status": DependencyPromotionStatus(
                self.promotion_status).value,
            "signature": self.signature,
            "metadata": dict(self.metadata),
            "recorded_at": self.recorded_at,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "DependencyDelta":
        return cls(
            task_id=str(raw.get("task_id") or ""),
            base_template_id=str(raw.get("base_template_id") or ""),
            base_template_version=str(
                raw.get("base_template_version") or ""),
            added_packages=_strings(raw.get("added_packages")),
            removed_packages=_strings(raw.get("removed_packages")),
            system_packages=_strings(raw.get("system_packages")),
            install_steps=_strings(raw.get("install_steps")),
            lockfile_changes=_mapping(raw.get("lockfile_changes")),
            cache_refs=_strings(raw.get("cache_refs")),
            install_duration_ms=int(str(
                raw.get("install_duration_ms") or 0)),
            success=bool(raw.get("success", False)),
            evidence=_mapping(raw.get("evidence")),
            promotion_status=str(
                raw.get("promotion_status") or "task_only"),
            metadata=_mapping(raw.get("metadata")),
            recorded_at=_float(raw.get("recorded_at"), time.time()),
        )


@dataclass(frozen=True)
class DependencyPromotionCandidate:
    signature: str
    template_id: str
    template_version: str
    occurrences: int
    success_rate: float
    install_duration_ms_average: float
    delta: DependencyDelta
    status: DependencyPromotionStatus | str = (
        DependencyPromotionStatus.CANDIDATE)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "signature": self.signature,
            "template_id": self.template_id,
            "template_version": self.template_version,
            "occurrences": self.occurrences,
            "success_rate": self.success_rate,
            "install_duration_ms_average": (
                self.install_duration_ms_average),
            "delta": self.delta.to_dict(),
            "status": DependencyPromotionStatus(self.status).value,
            "metadata": dict(self.metadata),
        }


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray)
    ):
        values = value
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values if (text := str(item).strip())))


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "DependencyDelta",
    "DependencyPromotionCandidate",
    "DependencyPromotionStatus",
]
