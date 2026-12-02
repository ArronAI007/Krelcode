"""Identity-independent usage and financial attribution."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True)
class UsageAttribution:
    """Who/workload/project/task a usage record belongs to.

    Authentication identity stays in ``RuntimeIdentity``. This object answers
    attribution questions and may deliberately combine several identities.
    """

    principal_id: str = ""
    tenant_id: str = ""
    organization_id: str = ""
    project_id: str = ""
    workspace_id: str = ""
    agent_id: str = ""
    workload_id: str = ""
    task_id: str = ""
    task_type: str = ""

    def __post_init__(self) -> None:
        for name in (
            "principal_id",
            "tenant_id",
            "organization_id",
            "project_id",
            "workspace_id",
            "agent_id",
            "workload_id",
            "task_id",
            "task_type",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())

    @property
    def billing_key(self) -> tuple[str, str]:
        return (self.tenant_id, self.project_id)

    @property
    def workload_key(self) -> tuple[str, str, str]:
        return (self.tenant_id, self.project_id, self.workload_id)

    @property
    def execution_key(self) -> tuple[str, str, str]:
        return (self.tenant_id, self.agent_id, self.task_id)

    def merged(
        self,
        *,
        principal_id: str = "",
        tenant_id: str = "",
        organization_id: str = "",
        project_id: str = "",
        workspace_id: str = "",
        agent_id: str = "",
        workload_id: str = "",
        task_id: str = "",
        task_type: str = "",
    ) -> "UsageAttribution":
        return UsageAttribution(
            principal_id=principal_id or self.principal_id,
            tenant_id=tenant_id or self.tenant_id,
            organization_id=organization_id or self.organization_id,
            project_id=project_id or self.project_id,
            workspace_id=workspace_id or self.workspace_id,
            agent_id=agent_id or self.agent_id,
            workload_id=workload_id or self.workload_id,
            task_id=task_id or self.task_id,
            task_type=task_type or self.task_type,
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "organization_id": self.organization_id,
            "project_id": self.project_id,
            "workspace_id": self.workspace_id,
            "agent_id": self.agent_id,
            "workload_id": self.workload_id,
            "task_id": self.task_id,
            "task_type": self.task_type,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object] | None) -> "UsageAttribution":
        if not isinstance(raw, Mapping):
            return cls()
        return cls(
            principal_id=str(raw.get("principal_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            organization_id=str(raw.get("organization_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            workspace_id=str(raw.get("workspace_id") or ""),
            agent_id=str(raw.get("agent_id") or ""),
            workload_id=str(raw.get("workload_id") or ""),
            task_id=str(raw.get("task_id") or ""),
            task_type=str(raw.get("task_type") or ""),
        )


def stable_project_id(
    workspace_root: str | Path,
    explicit_project_id: str = "",
) -> str:
    """Return a stable project identifier without exposing a filesystem path."""
    explicit = str(explicit_project_id or "").strip()
    if explicit and not _looks_like_path(explicit):
        return explicit
    source = explicit or str(Path(workspace_root).expanduser().resolve())
    return "project-" + hashlib.sha256(
        source.encode("utf-8")).hexdigest()[:24]


def _looks_like_path(value: str) -> bool:
    return (
        value.startswith(("/", "./", "../", "~"))
        or "\\" in value
        or (len(value) > 2 and value[1:3] in {":\\", ":/"})
    )


__all__ = ["UsageAttribution", "stable_project_id"]
