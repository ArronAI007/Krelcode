"""Unified, side-effect-free lifecycle planning for Catalog objects."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
)
from .storage_lifecycle import (
    StorageLifecycleAction,
    StorageTemperature,
)


@dataclass(frozen=True)
class CatalogLifecycleRule:
    rule_id: str
    object_kinds: tuple[StateObjectKind | str, ...] = ()
    source_systems: tuple[str, ...] = ()
    retention_rule_ids: tuple[str, ...] = ()
    sensitivities: tuple[str, ...] = ()
    warm_after_seconds: float = 24 * 60 * 60
    cold_after_seconds: float = 7 * 24 * 60 * 60
    delete_after_seconds: float | None = None
    allow_delete: bool = False
    executor_id: str = ""
    priority: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "rule_id", str(self.rule_id or "").strip())
        if not self.rule_id:
            raise ValueError("CatalogLifecycleRule.rule_id 不能为空")
        object.__setattr__(
            self,
            "object_kinds",
            tuple(StateObjectKind(item) for item in self.object_kinds),
        )
        for name in (
            "source_systems",
            "retention_rule_ids",
            "sensitivities",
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
        for name in ("warm_after_seconds", "cold_after_seconds"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        if self.cold_after_seconds < self.warm_after_seconds:
            object.__setattr__(
                self, "cold_after_seconds", self.warm_after_seconds)
        if self.delete_after_seconds is not None:
            object.__setattr__(
                self,
                "delete_after_seconds",
                max(0.0, float(self.delete_after_seconds)),
            )
        object.__setattr__(self, "allow_delete", bool(self.allow_delete))
        object.__setattr__(
            self, "executor_id", str(self.executor_id or "").strip())
        object.__setattr__(self, "priority", int(self.priority))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class CatalogLifecyclePolicy:
    policy_id: str = "catalog-default"
    version: str = "1"
    rules: tuple[CatalogLifecycleRule, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "policy_id", str(self.policy_id or "").strip())
        object.__setattr__(
            self, "version", str(self.version or "").strip())
        if not self.policy_id or not self.version:
            raise ValueError(
                "CatalogLifecyclePolicy 缺少 policy_id/version")
        object.__setattr__(
            self,
            "rules",
            tuple(sorted(
                self.rules,
                key=lambda item: (-item.priority, item.rule_id),
            )),
        )


@dataclass(frozen=True)
class CatalogLifecycleDecision:
    object_id: str
    action: StorageLifecycleAction | str
    temperature: StorageTemperature | str
    policy_id: str
    rule_id: str
    executor_id: str
    reason: str
    object_kind: StateObjectKind | str
    size_bytes: int = 0
    rebuildable: bool = False
    rebuild_cost_class: RebuildCostClass | str = RebuildCostClass.NONE
    retention_rule_id: str = ""
    protected: bool = False
    estimated_cost_usd: float = 0.0
    last_used_at: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "object_id",
            "policy_id",
            "rule_id",
            "executor_id",
            "reason",
            "retention_rule_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "object_kind", StateObjectKind(self.object_kind))
        object.__setattr__(
            self, "action", StorageLifecycleAction(self.action))
        object.__setattr__(
            self, "temperature", StorageTemperature(self.temperature))
        object.__setattr__(
            self,
            "rebuild_cost_class",
            RebuildCostClass(self.rebuild_cost_class),
        )
        object.__setattr__(
            self, "size_bytes", max(0, int(self.size_bytes)))
        object.__setattr__(self, "rebuildable", bool(self.rebuildable))
        object.__setattr__(self, "protected", bool(self.protected))
        object.__setattr__(
            self,
            "estimated_cost_usd",
            max(0.0, float(self.estimated_cost_usd)),
        )
        object.__setattr__(
            self, "last_used_at", max(0.0, float(self.last_used_at)))

    def to_dict(self) -> dict[str, object]:
        return {
            "object_id": self.object_id,
            "object_kind": StateObjectKind(self.object_kind).value,
            "action": StorageLifecycleAction(self.action).value,
            "temperature": StorageTemperature(self.temperature).value,
            "policy_id": self.policy_id,
            "rule_id": self.rule_id,
            "executor_id": self.executor_id,
            "reason": self.reason,
            "size_bytes": self.size_bytes,
            "rebuildable": self.rebuildable,
            "rebuild_cost_class": RebuildCostClass(
                self.rebuild_cost_class).value,
            "retention_rule_id": self.retention_rule_id,
            "protected": self.protected,
            "estimated_cost_usd": self.estimated_cost_usd,
            "last_used_at": self.last_used_at,
        }


@dataclass(frozen=True)
class CatalogLifecyclePlan:
    plan_id: str
    generated_at: float
    policy_id: str
    policy_version: str
    decisions: tuple[CatalogLifecycleDecision, ...] = ()
    dry_run: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "plan_id",
            str(self.plan_id or f"lifecycle-plan-{uuid.uuid4().hex[:16]}"),
        )
        object.__setattr__(
            self, "generated_at", max(0.0, float(self.generated_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def action_counts(self) -> Mapping[str, int]:
        counts: dict[str, int] = {}
        for item in self.decisions:
            key = StorageLifecycleAction(item.action).value
            counts[key] = counts.get(key, 0) + 1
        return MappingProxyType(counts)

    @property
    def executor_counts(self) -> Mapping[str, int]:
        counts: dict[str, int] = {}
        for item in self.decisions:
            key = item.executor_id or "unassigned"
            counts[key] = counts.get(key, 0) + 1
        return MappingProxyType(counts)

    @property
    def bytes_by_action(self) -> Mapping[str, int]:
        output: dict[str, int] = {}
        for item in self.decisions:
            key = StorageLifecycleAction(item.action).value
            output[key] = output.get(key, 0) + item.size_bytes
        return MappingProxyType(output)

    @property
    def total_bytes(self) -> int:
        return sum(item.size_bytes for item in self.decisions)

    @property
    def estimated_monthly_cost_usd(self) -> float:
        return round(sum(
            item.estimated_cost_usd for item in self.decisions), 8)

    @property
    def protected_object_ids(self) -> tuple[str, ...]:
        return tuple(
            item.object_id for item in self.decisions if item.protected)

    def to_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "generated_at": self.generated_at,
            "policy_id": self.policy_id,
            "policy_version": self.policy_version,
            "dry_run": self.dry_run,
            "total_objects": len(self.decisions),
            "total_bytes": self.total_bytes,
            "estimated_monthly_cost_usd": (
                self.estimated_monthly_cost_usd),
            "action_counts": dict(self.action_counts),
            "executor_counts": dict(self.executor_counts),
            "bytes_by_action": dict(self.bytes_by_action),
            "protected_object_ids": list(self.protected_object_ids),
            "decisions": [item.to_dict() for item in self.decisions],
            "metadata": dict(self.metadata),
        }


def default_catalog_lifecycle_policy() -> CatalogLifecyclePolicy:
    return CatalogLifecyclePolicy(rules=(
        CatalogLifecycleRule(
            rule_id="active-task-state",
            object_kinds=(
                StateObjectKind.TASK_STATE,
                StateObjectKind.EXECUTION,
                StateObjectKind.CHECKPOINT,
                StateObjectKind.SNAPSHOT,
            ),
            warm_after_seconds=24 * 60 * 60,
            cold_after_seconds=7 * 24 * 60 * 60,
            executor_id="task-state-lifecycle",
            priority=20,
        ),
        CatalogLifecycleRule(
            rule_id="memory-retention",
            object_kinds=(StateObjectKind.MEMORY,),
            warm_after_seconds=30 * 24 * 60 * 60,
            cold_after_seconds=180 * 24 * 60 * 60,
            executor_id="memory-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="knowledge-source-retention",
            object_kinds=(StateObjectKind.KNOWLEDGE_DOCUMENT,),
            warm_after_seconds=30 * 24 * 60 * 60,
            cold_after_seconds=180 * 24 * 60 * 60,
            executor_id="knowledge-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="knowledge-derived-retention",
            object_kinds=(
                StateObjectKind.KNOWLEDGE_CHUNK,
                StateObjectKind.CONTEXT_SUMMARY,
            ),
            warm_after_seconds=7 * 24 * 60 * 60,
            cold_after_seconds=30 * 24 * 60 * 60,
            executor_id="knowledge-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="graph-derived-retention",
            object_kinds=(
                StateObjectKind.SEMANTIC_ENTITY,
                StateObjectKind.SEMANTIC_RELATION,
            ),
            warm_after_seconds=7 * 24 * 60 * 60,
            cold_after_seconds=30 * 24 * 60 * 60,
            executor_id="graph-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="cache-and-view-retention",
            object_kinds=(
                StateObjectKind.REPO_MAP_CACHE,
                StateObjectKind.DERIVED_VIEW,
            ),
            warm_after_seconds=60 * 60,
            cold_after_seconds=24 * 60 * 60,
            executor_id="derived-view-lifecycle",
            priority=30,
        ),
        CatalogLifecycleRule(
            rule_id="artifact-evidence-retention",
            object_kinds=(
                StateObjectKind.ARTIFACT,
                StateObjectKind.EVIDENCE,
                StateObjectKind.WORKSPACE,
                StateObjectKind.EVENT_LOG,
            ),
            warm_after_seconds=7 * 24 * 60 * 60,
            cold_after_seconds=30 * 24 * 60 * 60,
            executor_id="artifact-lifecycle",
            priority=20,
        ),
    ))


def catalog_temperature_for_age(
    age_seconds: float,
    rule: CatalogLifecycleRule,
) -> StorageTemperature:
    age = max(0.0, float(age_seconds))
    if age >= rule.cold_after_seconds:
        return StorageTemperature.COLD
    if age >= rule.warm_after_seconds:
        return StorageTemperature.WARM
    return StorageTemperature.HOT


def ensure_lifecycle_action_compatible(
    manifest: StateObjectManifest,
    action: StorageLifecycleAction | str,
) -> StorageLifecycleAction:
    resolved = StorageLifecycleAction(action)
    if (
        resolved is StorageLifecycleAction.DELETE
        and not manifest.rebuildable
        and manifest.status is StateObjectStatus.LEGAL_HOLD
    ):
        return StorageLifecycleAction.KEEP_HOT
    return resolved


def planning_timestamp(now: float | None = None) -> float:
    return time.time() if now is None else max(0.0, float(now))


__all__ = [
    "CatalogLifecycleDecision",
    "CatalogLifecyclePlan",
    "CatalogLifecyclePolicy",
    "CatalogLifecycleRule",
    "catalog_temperature_for_age",
    "default_catalog_lifecycle_policy",
    "ensure_lifecycle_action_compatible",
    "planning_timestamp",
]
