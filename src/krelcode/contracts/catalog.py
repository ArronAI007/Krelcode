"""Catalog policy references, visibility, lineage and usage contracts."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class MetadataVisibility(str, Enum):
    PUBLIC = "public"
    TENANT = "tenant"
    ORGANIZATION = "organization"
    PROJECT = "project"
    PRIVATE = "private"
    SYSTEM = "system"


class CatalogLineageAction(str, Enum):
    CREATED = "created"
    UPDATED = "updated"
    DERIVED_FROM = "derived_from"
    INDEXED = "indexed"
    RETRIEVED = "retrieved"
    USED = "used"
    INVALIDATED = "invalidated"
    DELETED = "deleted"
    REVOKED = "revoked"


@dataclass(frozen=True)
class PolicyRef:
    """Stable reference to governance policy, never the policy body."""

    policy_id: str
    version: str = "1"
    sensitivity: str = "internal"
    visibility: MetadataVisibility | str = MetadataVisibility.PROJECT
    retention: str = ""
    region: str = ""
    redaction_profile: str = ""
    approval_required: bool = False

    def __post_init__(self) -> None:
        for name in (
            "policy_id",
            "version",
            "sensitivity",
            "retention",
            "region",
            "redaction_profile",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.policy_id or not self.version:
            raise ValueError("PolicyRef 缺少 policy_id/version")
        object.__setattr__(
            self, "visibility", MetadataVisibility(self.visibility))
        object.__setattr__(
            self, "approval_required", bool(self.approval_required))

    def to_dict(self) -> dict[str, object]:
        return {
            "policy_id": self.policy_id,
            "version": self.version,
            "sensitivity": self.sensitivity,
            "visibility": MetadataVisibility(self.visibility).value,
            "retention": self.retention,
            "region": self.region,
            "redaction_profile": self.redaction_profile,
            "approval_required": self.approval_required,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "PolicyRef":
        return cls(
            policy_id=str(raw.get("policy_id") or ""),
            version=str(raw.get("version") or "1"),
            sensitivity=str(raw.get("sensitivity") or "internal"),
            visibility=str(raw.get("visibility") or "project"),
            retention=str(raw.get("retention") or ""),
            region=str(raw.get("region") or ""),
            redaction_profile=str(raw.get("redaction_profile") or ""),
            approval_required=bool(raw.get("approval_required", False)),
        )


@dataclass(frozen=True)
class CatalogLineageEvent:
    event_id: str
    action: CatalogLineageAction | str
    subject_id: str
    related_ids: tuple[str, ...] = ()
    tenant_id: str = ""
    project_id: str = ""
    workspace_id: str = ""
    agent_id: str = ""
    principal_id: str = ""
    task_id: str = ""
    execution_id: str = ""
    source: str = ""
    source_version: str = ""
    source_digest: str = ""
    at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "event_id",
            "subject_id",
            "tenant_id",
            "project_id",
            "workspace_id",
            "agent_id",
            "principal_id",
            "task_id",
            "execution_id",
            "source",
            "source_version",
            "source_digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.event_id or not self.subject_id:
            raise ValueError("CatalogLineageEvent 缺少 event_id/subject_id")
        object.__setattr__(self, "action", CatalogLineageAction(self.action))
        object.__setattr__(
            self,
            "related_ids",
            tuple(dict.fromkeys(
                str(item) for item in self.related_ids if str(item)
            )),
        )
        object.__setattr__(self, "at", max(0.0, float(self.at or time.time())))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "action": CatalogLineageAction(self.action).value,
            "subject_id": self.subject_id,
            "related_ids": list(self.related_ids),
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "workspace_id": self.workspace_id,
            "agent_id": self.agent_id,
            "principal_id": self.principal_id,
            "task_id": self.task_id,
            "execution_id": self.execution_id,
            "source": self.source,
            "source_version": self.source_version,
            "source_digest": self.source_digest,
            "at": self.at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CatalogQuery:
    object_ids: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    tenant_id: str = ""
    organization_id: str = ""
    project_id: str = ""
    workspace_id: str = ""
    agent_id: str = ""
    principal_id: str = ""
    task_id: str = ""
    execution_id: str = ""
    sensitivity: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    include_expired: bool = False
    limit: int = 50
    offset: int = 0

    def __post_init__(self) -> None:
        for name in (
            "object_ids", "kinds", "statuses", "sensitivity", "tags",
        ):
            object.__setattr__(
                self,
                name,
                tuple(dict.fromkeys(
                    str(item) for item in getattr(self, name)
                    if str(item)
                )),
            )
        for name in (
            "tenant_id",
            "organization_id",
            "project_id",
            "workspace_id",
            "agent_id",
            "principal_id",
            "task_id",
            "execution_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "limit", max(1, min(int(self.limit), 200)))
        object.__setattr__(self, "offset", max(0, int(self.offset)))
        object.__setattr__(self, "include_expired", bool(self.include_expired))


__all__ = [
    "CatalogLineageAction",
    "CatalogLineageEvent",
    "CatalogQuery",
    "MetadataVisibility",
    "PolicyRef",
]
