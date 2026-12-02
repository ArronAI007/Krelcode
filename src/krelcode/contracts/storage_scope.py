"""Caller scope shared by scoped storage read boundaries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


class StorageScopeError(ValueError):
    """Raised when strict storage access is missing required identity."""


_DEFAULT_REQUIRED_FIELDS = (
    "tenant_id",
    "principal_id",
    "workspace_id",
)
_SCOPE_FIELDS = (
    "tenant_id",
    "organization_id",
    "principal_id",
    "project_id",
    "workspace_id",
    "agent_id",
    "session_id",
    "task_id",
    "execution_id",
)


@dataclass(frozen=True)
class StorageAccessScope:
    """Identity used to enforce one storage read or mutation.

    An omitted scope preserves local single-user compatibility. Once supplied,
    every non-empty scope field must match the stored object. Strict mode also
    rejects incomplete caller identity and objects that lack the requested
    boundary.
    """

    tenant_id: str = ""
    organization_id: str = ""
    principal_id: str = ""
    project_id: str = ""
    workspace_id: str = ""
    agent_id: str = ""
    session_id: str = ""
    task_id: str = ""
    execution_id: str = ""
    strict: bool = False
    required_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in _SCOPE_FIELDS:
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        raw_required = self.required_fields
        if self.strict and not raw_required:
            raw_required = _DEFAULT_REQUIRED_FIELDS
        required = tuple(dict.fromkeys(
            str(name).strip()
            for name in raw_required
            if str(name).strip()
        ))
        invalid = set(required).difference(_SCOPE_FIELDS)
        if invalid:
            raise ValueError(
                "StorageAccessScope.required_fields 含未知字段: "
                + ", ".join(sorted(invalid)))
        object.__setattr__(self, "strict", bool(self.strict))
        object.__setattr__(self, "required_fields", required)

    @property
    def bounded(self) -> bool:
        return any(str(getattr(self, name) or "") for name in _SCOPE_FIELDS)

    def validate(self) -> None:
        missing = tuple(
            name for name in self.required_fields
            if not str(getattr(self, name) or "").strip()
        )
        if missing:
            raise StorageScopeError(
                "存储访问缺少必需作用域: " + ", ".join(missing))

    def allows(self, actual: Mapping[str, object]) -> bool:
        """Return whether all caller-provided scope fields match."""
        self.validate()
        for name in _SCOPE_FIELDS:
            expected = str(getattr(self, name) or "").strip()
            if not expected:
                continue
            observed = str(actual.get(name) or "").strip()
            if not observed or observed != expected:
                return False
        return True

    def as_dict(self) -> dict[str, object]:
        return {
            **{
                name: str(getattr(self, name) or "")
                for name in _SCOPE_FIELDS
            },
            "strict": self.strict,
            "required_fields": list(self.required_fields),
        }


def require_enterprise_access_scope(
    *,
    tenant_id: str,
    principal_id: str,
    workspace_id: str,
    project_id: str = "",
    session_id: str = "",
    task_id: str = "",
    execution_id: str = "",
) -> StorageAccessScope:
    scope = StorageAccessScope(
        tenant_id=tenant_id,
        principal_id=principal_id,
        workspace_id=workspace_id,
        project_id=project_id,
        session_id=session_id,
        task_id=task_id,
        execution_id=execution_id,
        strict=True,
    )
    scope.validate()
    return scope


__all__ = [
    "require_enterprise_access_scope",
    "StorageAccessScope",
    "StorageScopeError",
]
