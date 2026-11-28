"""In-memory dependency graph for governed asset deletion."""

from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from typing import Iterable

from ..contracts.asset import (
    AssetDeletionMode,
    AssetDeletionPlan,
    AssetDeletionResult,
    AssetEnvelope,
    AssetScope,
    AssetStatus,
    AssetTombstone,
)


class AssetDependencyGraph:
    def __init__(self, assets: Iterable[AssetEnvelope] = ()) -> None:
        self._assets: dict[str, AssetEnvelope] = {}
        for asset in assets:
            self.add(asset)

    def add(self, asset: AssetEnvelope) -> None:
        self._assets[asset.asset_id] = asset

    def get(self, asset_id: str) -> AssetEnvelope | None:
        return self._assets.get(str(asset_id or "").strip())

    def relationship_issues(self) -> tuple[str, ...]:
        issues: list[str] = []
        for asset in self._assets.values():
            issues.extend(
                f"{asset.asset_id}:{issue}"
                for issue in asset.scope_identity_issues()
            )
            for parent_id in asset.derived_from:
                parent = self._assets.get(parent_id)
                if parent is None:
                    issues.append(
                        f"{asset.asset_id}:missing-parent:{parent_id}")
                    continue
                allowed, reason = asset.can_derive_from(parent)
                if not allowed:
                    issues.append(
                        f"{asset.asset_id}:cross-scope-derivation:"
                        f"{parent_id}:{reason}")
        return tuple(issues)

    def authorize(
        self,
        asset_id: str,
        *,
        principal_id: str = "",
        tenant_id: str = "",
        organization_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
    ) -> tuple[bool, str, AssetEnvelope | None]:
        asset = self.get(asset_id)
        if asset is None:
            return False, "asset-not-found", None
        allowed, reason = asset.allows_identity(
            principal_id=principal_id,
            tenant_id=tenant_id,
            organization_id=organization_id,
            project_id=project_id,
            session_id=session_id,
            task_id=task_id,
            require_scope_context=any((
                principal_id, tenant_id, organization_id, project_id,
                session_id, task_id,
            )),
        )
        return allowed, reason, asset

    def plan_delete(
        self,
        asset_id: str,
        *,
        mode: AssetDeletionMode | str = AssetDeletionMode.QUARANTINE,
    ) -> AssetDeletionPlan:
        normalized_mode = AssetDeletionMode(mode)
        root = str(asset_id or "").strip()
        children: dict[str, set[str]] = defaultdict(set)
        for asset in self._assets.values():
            for parent in asset.derived_from:
                children[parent].add(asset.asset_id)
        affected: list[str] = []
        blocked: list[str] = []
        pending = [root]
        seen: set[str] = set()
        while pending:
            current = pending.pop(0)
            if current in seen:
                continue
            seen.add(current)
            if current in self._assets:
                affected.append(current)
            blocked.extend(sorted(children.get(current, ())))
            pending.extend(sorted(children.get(current, ())))
        return AssetDeletionPlan(
            root_asset_id=root,
            mode=normalized_mode,
            affected_asset_ids=tuple(affected),
            blocked_asset_ids=tuple(blocked),
            purge_asset_ids=(
                tuple(affected)
                if normalized_mode is not AssetDeletionMode.QUARANTINE
                else ()
            ),
            evidence={
                "asset_count": len(self._assets),
                "derived_count": max(0, len(affected) - 1),
                "scope": (
                    AssetScope(self._assets[root].scope).value
                    if root in self._assets else ""),
            },
        )


class AssetGovernanceRegistry(AssetDependencyGraph):
    """In-memory asset authorization, derivation and revocation control plane."""

    def __init__(self, assets: Iterable[AssetEnvelope] = ()) -> None:
        super().__init__(assets)
        self._tombstones: dict[str, AssetTombstone] = {}

    def derive(
        self,
        asset: AssetEnvelope,
        *,
        parent_ids: Iterable[str],
    ) -> AssetEnvelope:
        parents = tuple(
            str(item).strip() for item in parent_ids if str(item).strip())
        if not parents:
            raise ValueError("派生资产必须声明 derived_from")
        for parent_id in parents:
            parent = self.get(parent_id)
            if parent is None:
                raise ValueError(f"未知父资产: {parent_id}")
            allowed, reason = asset.can_derive_from(parent)
            if not allowed:
                raise ValueError(
                    f"资产 {asset.asset_id} 不能派生自 {parent_id}: {reason}")
        derived = AssetEnvelope.from_dict({
            **asset.to_dict(),
            "derived_from": parents,
        })
        self.add(derived)
        return derived

    def apply_delete(
        self,
        asset_id: str,
        *,
        mode: AssetDeletionMode | str = AssetDeletionMode.QUARANTINE,
        reason: str = "",
        policy_version: str = "",
        revalidation_targets: Iterable[str] = (),
    ) -> AssetDeletionResult:
        normalized_mode = AssetDeletionMode(mode)
        plan = self.plan_delete(asset_id, mode=normalized_mode)
        now = time.time()
        status = (
            AssetStatus.QUARANTINED
            if normalized_mode is AssetDeletionMode.QUARANTINE
            else AssetStatus.DELETED
        )
        updated: list[AssetEnvelope] = []
        for affected_id in plan.affected_asset_ids:
            asset = self.get(affected_id)
            if asset is None:
                continue
            changed = asset.with_status(
                status,
                reason=reason,
                revoked_at=now,
            )
            changed = AssetEnvelope.from_dict({
                **changed.to_dict(),
                "updated_at": now,
                "policy_version": policy_version or changed.policy_version,
            })
            self.add(changed)
            updated.append(changed)
        tombstone = AssetTombstone(
            tombstone_id=_digest({
                "root": plan.root_asset_id,
                "assets": plan.affected_asset_ids,
                "mode": normalized_mode.value,
                "at": now,
            })[:24],
            root_asset_id=plan.root_asset_id,
            asset_ids=plan.affected_asset_ids,
            deleted_at=now,
            reason=reason,
            policy_version=policy_version,
            evidence={
                "mode": normalized_mode.value,
                "blocked_asset_ids": list(plan.blocked_asset_ids),
                "purged_asset_ids": list(plan.purge_asset_ids),
            },
        )
        self._tombstones[tombstone.tombstone_id] = tombstone
        return AssetDeletionResult(
            plan=AssetDeletionPlan(
                root_asset_id=plan.root_asset_id,
                mode=normalized_mode,
                affected_asset_ids=plan.affected_asset_ids,
                blocked_asset_ids=plan.blocked_asset_ids,
                purge_asset_ids=plan.purge_asset_ids,
                tombstone_id=tombstone.tombstone_id,
                revalidation_required=True,
                evidence=plan.evidence,
            ),
            tombstone=tombstone,
            updated_assets=tuple(updated),
            purged_asset_ids=(
                plan.purge_asset_ids
                if normalized_mode is not AssetDeletionMode.QUARANTINE
                else ()
            ),
            revalidation_targets=tuple(dict.fromkeys(
                str(item) for item in revalidation_targets if str(item))),
        )

    @property
    def tombstones(self) -> tuple[AssetTombstone, ...]:
        return tuple(self._tombstones.values())


def _digest(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


__all__ = ["AssetDependencyGraph", "AssetGovernanceRegistry"]
