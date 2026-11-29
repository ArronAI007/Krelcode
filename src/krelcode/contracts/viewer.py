"""Viewer identity and detail policy shared by every event surface."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class ViewerRole(str, Enum):
    OWNER = "owner"
    APPROVER = "approver"
    OPERATOR = "operator"
    OBSERVER = "observer"


class DetailLevel(str, Enum):
    BUSINESS = "business"
    OPERATOR = "operator"
    DEBUG = "debug"


@dataclass(frozen=True)
class ViewerContext:
    principal_id: str
    tenant_id: str
    roles: tuple[ViewerRole, ...] = (ViewerRole.OWNER,)
    detail_level: DetailLevel | str = DetailLevel.BUSINESS
    metadata: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "principal_id", str(self.principal_id or "").strip())
        object.__setattr__(
            self, "tenant_id", str(self.tenant_id or "").strip())
        roles = tuple(
            ViewerRole(item) for item in (self.roles or (ViewerRole.OWNER,)))
        object.__setattr__(self, "roles", tuple(dict.fromkeys(roles)))
        object.__setattr__(
            self, "detail_level", DetailLevel(self.detail_level))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata or {})))

    def has_role(self, role: ViewerRole) -> bool:
        return role in self.roles

    @property
    def is_operator(self) -> bool:
        return self.has_role(ViewerRole.OPERATOR)

    @property
    def is_approver(self) -> bool:
        return self.has_role(ViewerRole.APPROVER)

    @property
    def is_observer(self) -> bool:
        return self.has_role(ViewerRole.OBSERVER)

    @property
    def is_observer_only(self) -> bool:
        return (
            self.is_observer
            and not (
                self.has_role(ViewerRole.OWNER)
                or self.is_approver
                or self.is_operator
            )
        )

    @property
    def can_debug(self) -> bool:
        return (
            self.is_operator
            and self.detail_level is DetailLevel.DEBUG
        )


__all__ = [
    "DetailLevel",
    "ViewerContext",
    "ViewerRole",
]
