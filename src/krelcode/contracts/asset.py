"""Shared governance envelope for reusable context and capability assets."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class AssetScope(str, Enum):
    GLOBAL = "global"
    TENANT = "tenant"
    ORGANIZATION = "organization"
    PROJECT = "project"
    USER = "user"
    SESSION = "session"
    TASK = "task"


class AssetSensitivity(str, Enum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class AssetRetention(str, Enum):
    EPHEMERAL = "ephemeral"
    SESSION = "session"
    TASK = "task"
    PROJECT = "project"
    ORGANIZATION = "organization"
    PERMANENT = "permanent"
    LEGAL_HOLD = "legal_hold"


class AssetStatus(str, Enum):
    ACTIVE = "active"
    QUARANTINED = "quarantined"
    REVOKED = "revoked"
    EXPIRED = "expired"
    DELETED = "deleted"


class AssetDeletionMode(str, Enum):
    QUARANTINE = "quarantine"
    CASCADE = "cascade"
    HARD_DELETE = "hard_delete"


@dataclass(frozen=True)
class AssetDeletionPlan:
    root_asset_id: str
    mode: AssetDeletionMode | str = AssetDeletionMode.QUARANTINE
    affected_asset_ids: tuple[str, ...] = ()
    blocked_asset_ids: tuple[str, ...] = ()
    purge_asset_ids: tuple[str, ...] = ()
    tombstone_id: str = ""
    revalidation_required: bool = True
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "root_asset_id", str(self.root_asset_id or "").strip())
        if not self.root_asset_id:
            raise ValueError("AssetDeletionPlan.root_asset_id 不能为空")
        object.__setattr__(self, "mode", AssetDeletionMode(self.mode))
        object.__setattr__(
            self,
            "affected_asset_ids",
            tuple(dict.fromkeys(self.affected_asset_ids)),
        )
        object.__setattr__(
            self,
            "blocked_asset_ids",
            tuple(dict.fromkeys(self.blocked_asset_ids)),
        )
        object.__setattr__(
            self,
            "purge_asset_ids",
            tuple(dict.fromkeys(self.purge_asset_ids)),
        )
        object.__setattr__(
            self, "tombstone_id", str(self.tombstone_id or "").strip())
        object.__setattr__(
            self, "revalidation_required", bool(self.revalidation_required))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "root_asset_id": self.root_asset_id,
            "mode": AssetDeletionMode(self.mode).value,
            "affected_asset_ids": list(self.affected_asset_ids),
            "blocked_asset_ids": list(self.blocked_asset_ids),
            "purge_asset_ids": list(self.purge_asset_ids),
            "tombstone_id": self.tombstone_id,
            "revalidation_required": self.revalidation_required,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class AssetEnvelope:
    asset_id: str
    asset_type: str
    scope: AssetScope | str = AssetScope.SESSION
    owner: str = ""
    tenant_id: str = ""
    organization_id: str = ""
    project_id: str = ""
    user_id: str = ""
    session_id: str = ""
    task_id: str = ""
    version: str = ""
    sensitivity: AssetSensitivity | str = AssetSensitivity.INTERNAL
    retention: AssetRetention | str = AssetRetention.SESSION
    status: AssetStatus | str = AssetStatus.ACTIVE
    expires_at: float | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    last_verified_at: float | None = None
    revoked_at: float | None = None
    content_digest: str = ""
    policy_version: str = ""
    deletion_reason: str = ""
    derived_from: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "asset_id", "asset_type", "owner", "tenant_id",
            "organization_id", "project_id", "user_id", "session_id",
            "task_id", "version", "content_digest", "policy_version",
            "deletion_reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.asset_id or not self.asset_type:
            raise ValueError("AssetEnvelope 缺少 asset_id/asset_type")
        object.__setattr__(self, "scope", AssetScope(self.scope))
        object.__setattr__(
            self, "sensitivity", AssetSensitivity(self.sensitivity))
        object.__setattr__(self, "retention", AssetRetention(self.retention))
        object.__setattr__(self, "status", AssetStatus(self.status))
        object.__setattr__(
            self,
            "expires_at",
            float(self.expires_at) if self.expires_at is not None else None,
        )
        for name in ("created_at", "updated_at"):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name) or 0.0)))
        for name in ("last_verified_at", "revoked_at"):
            value = getattr(self, name)
            object.__setattr__(
                self, name, float(value) if value is not None else None)
        object.__setattr__(
            self,
            "derived_from",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.derived_from
                if str(item).strip()
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def allows_identity(
        self,
        *,
        principal_id: str = "",
        tenant_id: str = "",
        organization_id: str = "",
        project_id: str = "",
        session_id: str = "",
        task_id: str = "",
        require_scope_context: bool = False,
    ) -> tuple[bool, str]:
        if AssetStatus(self.status) is not AssetStatus.ACTIVE:
            return False, f"asset-{AssetStatus(self.status).value}"
        checks = (
            ("tenant", self.tenant_id, tenant_id),
            ("organization", self.organization_id, organization_id),
            ("project", self.project_id, project_id),
            ("session", self.session_id, session_id),
            ("task", self.task_id, task_id),
            ("owner", (
                self.user_id
                if AssetScope(self.scope) is AssetScope.USER else ""
            ), principal_id),
        )
        for name, expected, actual in checks:
            if expected and actual and expected != actual:
                return False, f"{name}-mismatch"
            if expected and not actual and require_scope_context:
                return False, f"{name}-context-missing"
        return True, ""

    def scope_identity_issues(self) -> tuple[str, ...]:
        scope = AssetScope(self.scope)
        required = {
            AssetScope.TENANT: "tenant_id",
            AssetScope.ORGANIZATION: "organization_id",
            AssetScope.PROJECT: "project_id",
            AssetScope.USER: "user_id",
            AssetScope.SESSION: "session_id",
            AssetScope.TASK: "task_id",
        }.get(scope)
        if required and not str(getattr(self, required) or "").strip():
            return (f"{scope.value}-scope-missing:{required}",)
        return ()

    def can_derive_from(self, parent: "AssetEnvelope") -> tuple[bool, str]:
        parent_scope = AssetScope(parent.scope)
        child_scope = AssetScope(self.scope)
        if parent_scope is AssetScope.GLOBAL:
            return True, ""
        if parent_scope is AssetScope.TENANT:
            if self.tenant_id != parent.tenant_id:
                return False, "tenant-mismatch"
        elif parent_scope is AssetScope.ORGANIZATION:
            if (
                self.tenant_id != parent.tenant_id
                or self.organization_id != parent.organization_id
            ):
                return False, "organization-mismatch"
        elif parent_scope is AssetScope.PROJECT:
            if (
                self.tenant_id != parent.tenant_id
                or self.project_id != parent.project_id
            ):
                return False, "project-mismatch"
        elif parent_scope is AssetScope.USER:
            if (
                self.tenant_id != parent.tenant_id
                or self.user_id != parent.user_id
            ):
                return False, "user-mismatch"
        elif parent_scope is AssetScope.SESSION:
            if (
                self.tenant_id != parent.tenant_id
                or self.session_id != parent.session_id
            ):
                return False, "session-mismatch"
        elif parent_scope is AssetScope.TASK:
            if (
                self.tenant_id != parent.tenant_id
                or self.task_id != parent.task_id
            ):
                return False, "task-mismatch"
        if child_scope is AssetScope.GLOBAL:
            return False, "global-cannot-derive-scoped-content"
        return True, ""

    def with_status(
        self,
        status: AssetStatus | str,
        *,
        reason: str = "",
        revoked_at: float | None = None,
    ) -> "AssetEnvelope":
        return AssetEnvelope(
            asset_id=self.asset_id,
            asset_type=self.asset_type,
            scope=self.scope,
            owner=self.owner,
            tenant_id=self.tenant_id,
            organization_id=self.organization_id,
            project_id=self.project_id,
            user_id=self.user_id,
            session_id=self.session_id,
            task_id=self.task_id,
            version=self.version,
            sensitivity=self.sensitivity,
            retention=self.retention,
            status=status,
            expires_at=self.expires_at,
            created_at=self.created_at,
            updated_at=self.updated_at,
            last_verified_at=self.last_verified_at,
            revoked_at=(
                revoked_at if revoked_at is not None else self.revoked_at),
            content_digest=self.content_digest,
            policy_version=self.policy_version,
            deletion_reason=reason or self.deletion_reason,
            derived_from=self.derived_from,
            metadata=self.metadata,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "asset_id": self.asset_id,
            "asset_type": self.asset_type,
            "scope": AssetScope(self.scope).value,
            "owner": self.owner,
            "tenant_id": self.tenant_id,
            "organization_id": self.organization_id,
            "project_id": self.project_id,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "version": self.version,
            "sensitivity": AssetSensitivity(self.sensitivity).value,
            "retention": AssetRetention(self.retention).value,
            "status": AssetStatus(self.status).value,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_verified_at": self.last_verified_at,
            "revoked_at": self.revoked_at,
            "content_digest": self.content_digest,
            "policy_version": self.policy_version,
            "deletion_reason": self.deletion_reason,
            "derived_from": list(self.derived_from),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "AssetEnvelope":
        derived = raw.get("derived_from")
        metadata = raw.get("metadata")
        expires = raw.get("expires_at")
        return cls(
            asset_id=str(raw.get("asset_id") or ""),
            asset_type=str(raw.get("asset_type") or ""),
            scope=str(raw.get("scope") or AssetScope.SESSION.value),
            owner=str(raw.get("owner") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            organization_id=str(raw.get("organization_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            user_id=str(raw.get("user_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            version=str(raw.get("version") or ""),
            sensitivity=str(
                raw.get("sensitivity") or AssetSensitivity.INTERNAL.value),
            retention=str(
                raw.get("retention") or AssetRetention.SESSION.value),
            status=str(raw.get("status") or AssetStatus.ACTIVE.value),
            expires_at=(
                float(str(expires))
                if expires not in (None, "") else None
            ),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
            last_verified_at=_optional_float(raw.get("last_verified_at")),
            revoked_at=_optional_float(raw.get("revoked_at")),
            content_digest=str(raw.get("content_digest") or ""),
            policy_version=str(raw.get("policy_version") or ""),
            deletion_reason=str(raw.get("deletion_reason") or ""),
            derived_from=(
                tuple(str(item) for item in derived)
                if isinstance(derived, (list, tuple)) else ()
            ),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}
            ),
        )


@dataclass(frozen=True)
class AssetTombstone:
    tombstone_id: str
    root_asset_id: str
    asset_ids: tuple[str, ...]
    deleted_at: float
    reason: str = ""
    policy_version: str = ""
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("tombstone_id", "root_asset_id", "reason", "policy_version"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.tombstone_id or not self.root_asset_id:
            raise ValueError("AssetTombstone 缺少 tombstone_id/root_asset_id")
        object.__setattr__(
            self, "asset_ids", tuple(dict.fromkeys(self.asset_ids)))
        object.__setattr__(
            self, "deleted_at", max(0.0, float(self.deleted_at or 0.0)))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def to_dict(self) -> dict[str, object]:
        return {
            "tombstone_id": self.tombstone_id,
            "root_asset_id": self.root_asset_id,
            "asset_ids": list(self.asset_ids),
            "deleted_at": self.deleted_at,
            "reason": self.reason,
            "policy_version": self.policy_version,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class AssetDeletionResult:
    plan: AssetDeletionPlan
    tombstone: AssetTombstone
    updated_assets: tuple[AssetEnvelope, ...] = ()
    purged_asset_ids: tuple[str, ...] = ()
    revalidation_targets: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "plan": self.plan.to_dict(),
            "tombstone": self.tombstone.to_dict(),
            "updated_assets": [
                item.to_dict() for item in self.updated_assets],
            "purged_asset_ids": list(self.purged_asset_ids),
            "revalidation_targets": list(self.revalidation_targets),
        }


def _optional_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


__all__ = [
    "AssetEnvelope",
    "AssetDeletionMode",
    "AssetDeletionPlan",
    "AssetDeletionResult",
    "AssetRetention",
    "AssetScope",
    "AssetSensitivity",
    "AssetStatus",
    "AssetTombstone",
]
