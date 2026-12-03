"""Project semantic graph contracts (entities and relations).

Split out of ``contracts.state_objects``."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

from krelcode.contracts.state_objects import SemanticEntityType, SemanticRelationType, StateScope

__all__ = [
    "ProjectSemanticEntity",
    "ProjectSemanticRelation",
]


@dataclass(frozen=True)
class ProjectSemanticEntity:
    entity_id: str
    entity_type: SemanticEntityType | str
    name: str
    scope: StateScope | str = StateScope.PROJECT
    tenant_id: str = ""
    project_id: str = ""
    source: str = ""
    version: str = ""
    digest: str = ""
    status: str = "active"
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "entity_id", "name", "tenant_id", "project_id",
            "source", "version", "digest", "status",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.entity_id or not self.name:
            raise ValueError("ProjectSemanticEntity 缺少 id/name")
        object.__setattr__(
            self, "entity_type", SemanticEntityType(self.entity_type))
        object.__setattr__(self, "scope", StateScope(self.scope))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "entity_id": self.entity_id,
            "entity_type": SemanticEntityType(self.entity_type).value,
            "name": self.name,
            "scope": StateScope(self.scope).value,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "source": self.source,
            "version": self.version,
            "digest": self.digest,
            "status": self.status,
            "metadata": dict(self.metadata),
        }

@dataclass(frozen=True)
class ProjectSemanticRelation:
    relation_id: str
    relation_type: SemanticRelationType | str
    source_entity_id: str
    target_entity_id: str
    confidence: float = 1.0
    source: str = ""
    digest: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "relation_id", "source_entity_id", "target_entity_id",
            "source", "digest",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not all((
            self.relation_id,
            self.source_entity_id,
            self.target_entity_id,
        )):
            raise ValueError("ProjectSemanticRelation 缺少 id/endpoint")
        object.__setattr__(
            self, "relation_type", SemanticRelationType(self.relation_type))
        object.__setattr__(
            self,
            "confidence",
            min(1.0, max(0.0, float(self.confidence))),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "relation_id": self.relation_id,
            "relation_type": SemanticRelationType(
                self.relation_type).value,
            "source_entity_id": self.source_entity_id,
            "target_entity_id": self.target_entity_id,
            "confidence": self.confidence,
            "source": self.source,
            "digest": self.digest,
            "metadata": dict(self.metadata),
        }
