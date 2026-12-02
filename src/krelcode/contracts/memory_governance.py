"""Memory sensitivity and capability-scoped access contracts."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Mapping, Sequence

from .asset import AssetSensitivity


MEMORY_SCOPES = frozenset({"user", "project", "session"})
MEMORY_TYPES = frozenset({
    "user", "feedback", "project", "reference",
})


def _strings(value: object) -> tuple[str, ...]:
    values: Sequence[object]
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        text for item in values
        if (text := str(item).strip().lower())
    ))


@dataclass(frozen=True)
class MemoryAccessGrant:
    """Capability-scoped read access for one Agent.

    ``None`` at the consuming boundary means legacy/unrestricted local access.
    An explicit grant is fail-closed: ``allow_all=False`` with no filters denies
    every entry.
    """

    grant_id: str = ""
    agent_id: str = ""
    read: bool = True
    allow_all: bool = False
    scopes: tuple[str, ...] = ()
    memory_types: tuple[str, ...] = ()
    sensitivities: tuple[str, ...] = ()
    memory_ids: tuple[str, ...] = ()
    team_ids: tuple[str, ...] = ()
    work_item_ids: tuple[str, ...] = ()
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "grant_id",
            str(self.grant_id or f"memgrant-{uuid.uuid4().hex[:16]}").strip(),
        )
        for name in (
            "scopes", "memory_types", "sensitivities", "memory_ids",
            "team_ids", "work_item_ids",
        ):
            object.__setattr__(
                self, name, _strings(getattr(self, name)))
        invalid_scopes = set(self.scopes) - MEMORY_SCOPES
        if invalid_scopes:
            raise ValueError(
                f"未知 Memory scope: {sorted(invalid_scopes)}")
        invalid_types = set(self.memory_types) - MEMORY_TYPES
        if invalid_types:
            raise ValueError(
                f"未知 Memory type: {sorted(invalid_types)}")
        for value in self.sensitivities:
            AssetSensitivity(value)
        object.__setattr__(self, "agent_id", str(self.agent_id or "").strip())
        object.__setattr__(self, "read", bool(self.read))
        object.__setattr__(self, "allow_all", bool(self.allow_all))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    def allows(
        self,
        *,
        memory_id: str,
        scope: str,
        memory_type: str,
        sensitivity: str,
        metadata: Mapping[str, object] | None = None,
    ) -> bool:
        if not self.read:
            return False
        values = metadata if isinstance(metadata, Mapping) else {}
        memory_team_ids = _strings(
            values.get("team_ids") or values.get("team_id"))
        memory_work_item_ids = _strings(
            values.get("work_item_ids") or values.get("work_item_id"))
        if (
            memory_team_ids
            and self.team_ids
            and not set(memory_team_ids).intersection(self.team_ids)
        ):
            return False
        if (
            memory_work_item_ids
            and self.work_item_ids
            and not set(memory_work_item_ids).intersection(
                self.work_item_ids)
        ):
            return False
        if self.allow_all:
            return True
        if not any((
            self.scopes,
            self.memory_types,
            self.sensitivities,
            self.memory_ids,
            self.team_ids,
            self.work_item_ids,
        )):
            return False
        if self.scopes and scope not in self.scopes:
            return False
        if self.memory_types and memory_type not in self.memory_types:
            return False
        if (
            self.sensitivities
            and sensitivity not in self.sensitivities
        ):
            return False
        if self.memory_ids and memory_id not in self.memory_ids:
            return False
        return True

    def to_dict(self) -> dict[str, object]:
        return {
            "grant_id": self.grant_id,
            "agent_id": self.agent_id,
            "read": self.read,
            "allow_all": self.allow_all,
            "scopes": list(self.scopes),
            "memory_types": list(self.memory_types),
            "sensitivities": list(self.sensitivities),
            "memory_ids": list(self.memory_ids),
            "team_ids": list(self.team_ids),
            "work_item_ids": list(self.work_item_ids),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "MemoryAccessGrant":
        values = dict(raw)
        raw_metadata = values.get("metadata")
        restrictions = any(
            _strings(values.get(name))
            for name in ("scopes", "memory_types", "sensitivities", "memory_ids")
        )
        return cls(
            grant_id=str(values.get("grant_id") or ""),
            agent_id=str(values.get("agent_id") or ""),
            read=bool(values.get("read", True)),
            allow_all=(
                bool(values.get("allow_all", False))
                and not restrictions
            ),
            scopes=_strings(values.get("scopes")),
            memory_types=_strings(values.get("memory_types")),
            sensitivities=_strings(values.get("sensitivities")),
            memory_ids=_strings(values.get("memory_ids")),
            team_ids=_strings(values.get("team_ids")),
            work_item_ids=_strings(values.get("work_item_ids")),
            metadata=(
                dict(raw_metadata)
                if isinstance(raw_metadata, Mapping) else {}
            ),
        )


def narrow_memory_access_grant(
    parent: MemoryAccessGrant | None,
    child: MemoryAccessGrant | None,
) -> MemoryAccessGrant | None:
    """Return child access with explicit fail-closed parent containment."""
    if child is None:
        return parent
    if parent is None:
        return child
    if child.read and not parent.read:
        raise ValueError("Memory access grant 不能扩大父级 read 权限")
    if child.allow_all and not parent.allow_all:
        raise ValueError("Memory access grant 不能从列表扩大到 allow_all")
    for name in (
        "scopes", "memory_types", "sensitivities", "memory_ids",
        "team_ids", "work_item_ids",
    ):
        parent_values = set(getattr(parent, name))
        child_values = set(getattr(child, name))
        if parent_values and not child_values:
            raise ValueError(
                f"Memory access grant 字段 {name} 不能取消父级限制")
        if child_values - parent_values and parent_values:
            raise ValueError(
                f"Memory access grant 字段 {name} 超出父级范围")
        if (
            not parent.allow_all
            and not parent_values
            and child_values
        ):
            raise ValueError(
                f"父级 Memory access grant 在 {name} 上拒绝全部，"
                "不能继续放行")
    return child


def scope_memory_access_to_team(
    parent: MemoryAccessGrant | None,
    *,
    team_id: str,
    work_item_id: str,
) -> MemoryAccessGrant:
    """Attach a non-widening Team/WorkItem boundary to Memory reads."""
    resolved_team = str(team_id or "").strip()
    resolved_item = str(work_item_id or "").strip()
    if not resolved_team or not resolved_item:
        raise ValueError("Team Memory boundary 需要 team/work_item")
    if parent is None:
        return MemoryAccessGrant(
            allow_all=True,
            team_ids=(resolved_team,),
            work_item_ids=(resolved_item,),
            metadata={"boundary_source": "team_context_view"},
        )
    if parent.team_ids and resolved_team not in parent.team_ids:
        raise ValueError("Team Memory access 超出父级 team 范围")
    if parent.work_item_ids and resolved_item not in parent.work_item_ids:
        raise ValueError("Team Memory access 超出父级 WorkItem 范围")
    if (
        not parent.allow_all
        and not any((
            parent.scopes,
            parent.memory_types,
            parent.sensitivities,
            parent.memory_ids,
        ))
    ):
        return parent
    return replace(
        parent,
        team_ids=parent.team_ids or (resolved_team,),
        work_item_ids=parent.work_item_ids or (resolved_item,),
        metadata={
            **dict(parent.metadata),
            "boundary_source": "team_context_view",
        },
    )


__all__ = [
    "MEMORY_SCOPES",
    "MEMORY_TYPES",
    "MemoryAccessGrant",
    "narrow_memory_access_grant",
    "scope_memory_access_to_team",
]
