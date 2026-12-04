"""Unified catalog lifecycle resolution and side-effect-free planning."""

from __future__ import annotations

import time
from typing import Iterable, Mapping, Sequence

from ..contracts.catalog_lifecycle import (
    CatalogLifecycleDecision,
    CatalogLifecyclePlan,
    CatalogLifecyclePolicy,
    CatalogLifecycleRule,
    catalog_temperature_for_age,
    ensure_lifecycle_action_compatible,
    planning_timestamp,
)
from krelcode.contracts.catalog_lifecycle_derivation import default_catalog_lifecycle_policy
from krelcode.contracts.state_objects import (
    RebuildCostClass,
    StateObjectKind,
    StateObjectManifest,
    StateObjectStatus,
    StateScope,
)
from ..contracts.storage_lifecycle import (
    StorageCostModel,
    StorageLifecycleAction,
    StorageRetentionClass,
    StorageTemperature,
)


class CatalogLifecyclePolicyResolver:
    """Select one policy and rule, then produce an auditable decision."""

    def __init__(
        self,
        policy: CatalogLifecyclePolicy | None = None,
        *,
        policies: Iterable[CatalogLifecyclePolicy] = (),
    ) -> None:
        self.default_policy = policy or default_catalog_lifecycle_policy()
        self.policies: dict[str, CatalogLifecyclePolicy] = {
            item.policy_id: item
            for item in (
                self.default_policy,
                *tuple(policies),
            )
        }
        self.cost_model = StorageCostModel()

    def resolve(
        self,
        manifest: StateObjectManifest,
        *,
        now: float | None = None,
    ) -> CatalogLifecycleDecision:
        observed = planning_timestamp(now)
        policy = self.policy_for(manifest)
        rule = self.rule_for(manifest, policy)
        age = max(
            0.0,
            observed - (
                manifest.last_used_at
                or manifest.updated_at
                or manifest.created_at
            ),
        )
        temperature = catalog_temperature_for_age(age, rule)
        action = StorageLifecycleAction.KEEP_HOT
        reason = "within active lifecycle window"
        protected = (
            manifest.status is StateObjectStatus.LEGAL_HOLD
            or manifest.retention == StorageRetentionClass.LEGAL_HOLD.value
        )
        if protected:
            reason = "legal hold"
        elif manifest.status in {
            StateObjectStatus.DELETED,
            StateObjectStatus.ARCHIVED,
        }:
            temperature = StorageTemperature.ARCHIVED
            reason = f"terminal status:{StateObjectStatus(manifest.status).value}"
        elif (
            manifest.status in {
                StateObjectStatus.STALE,
                StateObjectStatus.SUPERSEDED,
            }
            and manifest.rebuildable
        ):
            action = StorageLifecycleAction.REBUILD
            temperature = StorageTemperature.COLD
            reason = "stale derived object is rebuildable"
        else:
            expiry = self._expiry(manifest, rule)
            if expiry is not None and observed >= expiry:
                if manifest.rebuildable:
                    action = StorageLifecycleAction.REBUILD
                    temperature = StorageTemperature.COLD
                    reason = "retention expired and object is rebuildable"
                elif rule.allow_delete:
                    action = StorageLifecycleAction.DELETE
                    temperature = StorageTemperature.ARCHIVED
                    reason = "retention expired and deletion is allowed"
                else:
                    action = StorageLifecycleAction.ARCHIVE_COLD
                    temperature = StorageTemperature.ARCHIVED
                    reason = "retention expired; preserve via archive"
            elif temperature is StorageTemperature.COLD:
                action = StorageLifecycleAction.ARCHIVE_COLD
                reason = "cold lifecycle window reached"
            elif temperature is StorageTemperature.WARM:
                action = StorageLifecycleAction.MOVE_WARM
                reason = "warm lifecycle window reached"
        action = ensure_lifecycle_action_compatible(manifest, action)
        estimate = self.cost_model.estimate(
            size_bytes=manifest.size_bytes,
            monthly_reads=manifest.access_count,
            restore_required=(
                action
                is StorageLifecycleAction.ARCHIVE_COLD
            ),
        )
        return CatalogLifecycleDecision(
            object_id=manifest.object_id,
            action=action,
            temperature=temperature,
            policy_id=policy.policy_id,
            rule_id=rule.rule_id,
            executor_id=rule.executor_id or _default_executor(
                manifest.object_kind),
            reason=reason,
            object_kind=manifest.object_kind,
            size_bytes=manifest.size_bytes,
            rebuildable=manifest.rebuildable,
            rebuild_cost_class=manifest.rebuild_cost_class,
            retention_rule_id=manifest.retention_rule_id,
            protected=protected,
            estimated_cost_usd=estimate.total,
            last_used_at=manifest.last_used_at,
        )

    def resolve_all(
        self,
        manifests: Sequence[StateObjectManifest],
        *,
        now: float | None = None,
    ) -> tuple[CatalogLifecycleDecision, ...]:
        return tuple(
            self.resolve(item, now=now)
            for item in sorted(manifests, key=lambda item: item.object_id)
        )

    def policy_for(
        self,
        manifest: StateObjectManifest,
    ) -> CatalogLifecyclePolicy:
        for policy_ref in manifest.policy_refs:
            selected = self.policies.get(policy_ref.policy_id)
            if selected is not None:
                return selected
        return self.default_policy

    def rule_for(
        self,
        manifest: StateObjectManifest,
        policy: CatalogLifecyclePolicy,
    ) -> CatalogLifecycleRule:
        matches = [
            item for item in policy.rules
            if self._matches(manifest, item)
        ]
        if matches:
            return matches[0]
        return CatalogLifecycleRule(
            rule_id=f"{policy.policy_id}:default",
            executor_id=_default_executor(manifest.object_kind),
            metadata={"fallback": True},
        )

    @staticmethod
    def _matches(
        manifest: StateObjectManifest,
        rule: CatalogLifecycleRule,
    ) -> bool:
        return (
            (
                not rule.object_kinds
                or StateObjectKind(manifest.object_kind) in rule.object_kinds
            )
            and (
                not rule.source_systems
                or manifest.source_system in rule.source_systems
            )
            and (
                not rule.retention_rule_ids
                or manifest.retention_rule_id in rule.retention_rule_ids
            )
            and (
                not rule.sensitivities
                or manifest.sensitivity in rule.sensitivities
            )
        )

    @staticmethod
    def _expiry(
        manifest: StateObjectManifest,
        rule: CatalogLifecycleRule,
    ) -> float | None:
        if manifest.expires_at is not None:
            return manifest.expires_at
        if rule.delete_after_seconds is None:
            return None
        return manifest.created_at + rule.delete_after_seconds


class LocalCatalogLifecyclePlanner:
    """Build a dry-run plan while leaving domain executors untouched."""

    def __init__(
        self,
        catalog: object,
        *,
        resolver: CatalogLifecyclePolicyResolver | None = None,
        policies: Iterable[CatalogLifecyclePolicy] = (),
    ) -> None:
        self.catalog = catalog
        self.resolver = resolver or CatalogLifecyclePolicyResolver(
            policies=policies)

    def plan(
        self,
        *,
        manifests: Sequence[StateObjectManifest] | None = None,
        now: float | None = None,
    ) -> CatalogLifecyclePlan:
        selected = tuple(manifests) if manifests is not None else self._all()
        decisions = self.resolver.resolve_all(selected, now=now)
        policy_ids = tuple(dict.fromkeys(
            item.policy_id for item in decisions))
        policy_id = (
            policy_ids[0]
            if len(policy_ids) == 1
            else "mixed"
            if policy_ids
            else self.resolver.default_policy.policy_id
        )
        policy_version = (
            self.resolver.policies[policy_id].version
            if policy_id in self.resolver.policies else "mixed"
        )
        return CatalogLifecyclePlan(
            plan_id="",
            generated_at=time.time() if now is None else float(now),
            policy_id=policy_id,
            policy_version=policy_version,
            decisions=decisions,
            dry_run=True,
            metadata={"executor_mode": "domain-owned"},
        )

    def _all(self) -> tuple[StateObjectManifest, ...]:
        method = getattr(self.catalog, "lifecycle_candidates", None)
        return tuple(method()) if callable(method) else ()


def _default_executor(kind: StateObjectKind | str) -> str:
    return {
        StateObjectKind.MEMORY: "memory-lifecycle",
        StateObjectKind.KNOWLEDGE_DOCUMENT: "knowledge-lifecycle",
        StateObjectKind.KNOWLEDGE_CHUNK: "knowledge-lifecycle",
        StateObjectKind.SEMANTIC_ENTITY: "graph-lifecycle",
        StateObjectKind.SEMANTIC_RELATION: "graph-lifecycle",
        StateObjectKind.REPO_MAP_CACHE: "derived-view-lifecycle",
        StateObjectKind.DERIVED_VIEW: "derived-view-lifecycle",
        StateObjectKind.TASK_STATE: "task-state-lifecycle",
        StateObjectKind.EXECUTION: "task-state-lifecycle",
        StateObjectKind.CHECKPOINT: "task-state-lifecycle",
        StateObjectKind.SNAPSHOT: "task-state-lifecycle",
        StateObjectKind.ARTIFACT: "artifact-lifecycle",
        StateObjectKind.EVIDENCE: "artifact-lifecycle",
        StateObjectKind.WORKSPACE: "artifact-lifecycle",
    }.get(StateObjectKind(kind), "catalog-lifecycle")


__all__ = [
    "CatalogLifecyclePolicyResolver",
    "LocalCatalogLifecyclePlanner",
]
