"""Local project semantic entities and relations for coding intelligence."""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from pathlib import Path
from typing import Mapping

from krelcode.contracts.state_objects import (
    RebuildCostClass,
    SemanticRelationType,
    StateConsistencyClass,
    StateObjectKind,
    StateObjectManifest,
    StateScope,
)
from krelcode.contracts.state_semantics import ProjectSemanticEntity, ProjectSemanticRelation
from krelcode.contracts.catalog import MetadataVisibility, PolicyRef


class LocalProjectSemanticGraph:
    def __init__(
        self,
        path: Path,
        *,
        state_object_catalog: object | None = None,
    ) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._entities: dict[str, ProjectSemanticEntity] = {}
        self._relations: dict[str, ProjectSemanticRelation] = {}
        self.state_object_catalog = state_object_catalog
        self._load()
        for entity in self._entities.values():
            self._publish_entity(entity)
        for relation in self._relations.values():
            self._publish_relation(relation)

    def upsert_entity(
        self,
        entity: ProjectSemanticEntity,
    ) -> ProjectSemanticEntity:
        with self._lock:
            self._entities[entity.entity_id] = entity
            self._publish_entity(entity)
            self._save()
            return entity

    def get_entity(self, entity_id: str) -> ProjectSemanticEntity | None:
        with self._lock:
            entity = self._entities.get(str(entity_id or ""))
        if entity is not None:
            self._record_access((entity.entity_id,))
        return entity

    def entities(
        self,
        *,
        project_id: str = "",
        entity_type: str = "",
    ) -> tuple[ProjectSemanticEntity, ...]:
        with self._lock:
            selected = tuple(
                item for item in self._entities.values()
                if (
                    not project_id
                    or item.project_id == project_id
                ) and (
                    not entity_type
                    or str(getattr(
                        item.entity_type, "value",
                        item.entity_type)) == entity_type
                )
            )
        self._record_access(
            tuple(item.entity_id for item in selected))
        return selected

    def upsert_relation(
        self,
        relation: ProjectSemanticRelation,
    ) -> ProjectSemanticRelation:
        with self._lock:
            if relation.source_entity_id not in self._entities:
                raise KeyError(
                    f"未知 source entity: {relation.source_entity_id}")
            if relation.target_entity_id not in self._entities:
                raise KeyError(
                    f"未知 target entity: {relation.target_entity_id}")
            self._relations[relation.relation_id] = relation
            self._publish_relation(relation)
            self._save()
            return relation

    def _publish_entity(self, entity: ProjectSemanticEntity) -> None:
        put = getattr(self.state_object_catalog, "put", None)
        if not callable(put):
            return
        put(StateObjectManifest(
            object_id=entity.entity_id,
            object_kind=StateObjectKind.SEMANTIC_ENTITY,
            scope=StateScope.PROJECT,
            tenant_id=entity.tenant_id,
            project_id=entity.project_id,
            owner=str(entity.metadata.get("owner") or ""),
            source=entity.source,
            source_system="project-semantic-graph",
            version=entity.version,
            digest=entity.digest,
            size_bytes=len(entity.name.encode("utf-8")),
            rebuildable=True,
            rebuild_cost_class=RebuildCostClass.MODERATE,
            retention_rule_id="graph:semantic-entity",
            consistency_class=StateConsistencyClass.RELATIONAL,
            physical_backend="project_semantic_graph",
            workspace_id=str(entity.metadata.get("workspace_id") or ""),
            agent_id=str(entity.metadata.get("agent_id") or ""),
            execution_id=str(entity.metadata.get("execution_id") or ""),
            policy_ref=PolicyRef(
                policy_id="semantic-entity-default",
                visibility=MetadataVisibility.PROJECT,
            ),
            metadata={
                "entity_type": entity.entity_type.value
                if hasattr(entity.entity_type, "value")
                else str(entity.entity_type),
            },
        ))

    def _publish_relation(self, relation: ProjectSemanticRelation) -> None:
        put = getattr(self.state_object_catalog, "put", None)
        if not callable(put):
            return
        source = self._entities.get(relation.source_entity_id)
        target = self._entities.get(relation.target_entity_id)
        if source is None or target is None:
            return
        put(StateObjectManifest(
            object_id=relation.relation_id,
            object_kind=StateObjectKind.SEMANTIC_RELATION,
            scope=StateScope.PROJECT,
            tenant_id=source.tenant_id,
            project_id=source.project_id,
            source=relation.source,
            source_system="project-semantic-graph",
            digest=relation.digest,
            size_bytes=0,
            rebuildable=True,
            rebuild_cost_class=RebuildCostClass.MODERATE,
            retention_rule_id="graph:semantic-relation",
            consistency_class=StateConsistencyClass.RELATIONAL,
            physical_backend="project_semantic_graph",
            policy_ref=PolicyRef(
                policy_id="semantic-relation-default",
                visibility=MetadataVisibility.PROJECT,
            ),
            derived_from=(source.entity_id, target.entity_id),
            metadata={
                "relation_type": (
                    relation.relation_type.value
                    if hasattr(relation.relation_type, "value")
                    else str(relation.relation_type)
                ),
                "confidence": relation.confidence,
            },
        ))
        add_derivation = getattr(
            self.state_object_catalog, "add_derivation", None)
        if callable(add_derivation):
            add_derivation(source.entity_id, relation.relation_id)
            add_derivation(target.entity_id, relation.relation_id)

    def relations(
        self,
        *,
        entity_id: str = "",
    ) -> tuple[ProjectSemanticRelation, ...]:
        with self._lock:
            selected = tuple(
                item for item in self._relations.values()
                if not entity_id
                or item.source_entity_id == entity_id
                or item.target_entity_id == entity_id
            )
        self._record_access(
            tuple(item.relation_id for item in selected))
        return selected

    def neighbors(
        self,
        entity_id: str,
        *,
        relation_types: tuple[SemanticRelationType | str, ...] = (),
        depth: int = 1,
    ) -> tuple[ProjectSemanticEntity, ...]:
        allowed = {
            SemanticRelationType(item) for item in relation_types
        } if relation_types else None
        with self._lock:
            selected = self._walk(
                entity_id,
                depth=max(1, int(depth)),
                reverse=False,
                allowed=allowed,
            )
        self._record_access(
            tuple(item.entity_id for item in selected))
        return selected

    def impact(
        self,
        entity_id: str,
        *,
        max_depth: int = 3,
    ) -> tuple[ProjectSemanticEntity, ...]:
        with self._lock:
            selected = self._walk(
                entity_id,
                depth=max(1, int(max_depth)),
                reverse=True,
                allowed={
                    SemanticRelationType.AFFECTS,
                    SemanticRelationType.DEPENDS_ON,
                },
            )
        self._record_access(
            tuple(item.entity_id for item in selected))
        return selected

    def delete_entity(self, entity_id: str) -> bool:
        with self._lock:
            if self._entities.pop(entity_id, None) is None:
                return False
            for relation_id, relation in tuple(self._relations.items()):
                if entity_id in {
                    relation.source_entity_id,
                    relation.target_entity_id,
                }:
                    self._relations.pop(relation_id, None)
            self._save()
            return True

    def _record_access(self, object_ids: tuple[str, ...]) -> None:
        record_access = getattr(
            self.state_object_catalog, "record_access", None)
        if not callable(record_access):
            return
        for object_id in object_ids:
            try:
                record_access(object_id)
            except KeyError:
                continue

    def _walk(
        self,
        start_id: str,
        *,
        depth: int,
        reverse: bool,
        allowed: set[SemanticRelationType] | None,
    ) -> tuple[ProjectSemanticEntity, ...]:
        queue = deque([(start_id, 0)])
        seen = {start_id}
        output: list[ProjectSemanticEntity] = []
        while queue:
            current, level = queue.popleft()
            if level >= depth:
                continue
            for relation in self._relations.values():
                if allowed is not None and relation.relation_type not in allowed:
                    continue
                source = (
                    relation.target_entity_id if reverse
                    else relation.source_entity_id
                )
                target = (
                    relation.source_entity_id if reverse
                    else relation.target_entity_id
                )
                if source != current or target in seen:
                    continue
                seen.add(target)
                entity = self._entities.get(target)
                if entity is not None:
                    output.append(entity)
                    queue.append((target, level + 1))
        return tuple(output)

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            return
        entities = raw.get("entities") if isinstance(raw, Mapping) else ()
        relations = raw.get("relations") if isinstance(raw, Mapping) else ()
        if isinstance(entities, list):
            for item in entities:
                if not isinstance(item, Mapping):
                    continue
                try:
                    entity = ProjectSemanticEntity(
                        entity_id=str(item.get("entity_id") or ""),
                        entity_type=str(item.get("entity_type") or "module"),
                        name=str(item.get("name") or ""),
                        scope=str(item.get("scope") or "project"),
                        tenant_id=str(item.get("tenant_id") or ""),
                        project_id=str(item.get("project_id") or ""),
                        source=str(item.get("source") or ""),
                        version=str(item.get("version") or ""),
                        digest=str(item.get("digest") or ""),
                        status=str(item.get("status") or "active"),
                        metadata=_mapping(item.get("metadata")),
                    )
                except (TypeError, ValueError):
                    continue
                self._entities[entity.entity_id] = entity
        if isinstance(relations, list):
            for item in relations:
                if not isinstance(item, Mapping):
                    continue
                try:
                    relation = ProjectSemanticRelation(
                        relation_id=str(item.get("relation_id") or ""),
                        relation_type=str(
                            item.get("relation_type") or "references"),
                        source_entity_id=str(
                            item.get("source_entity_id") or ""),
                        target_entity_id=str(
                            item.get("target_entity_id") or ""),
                        confidence=float(str(
                            item.get("confidence") or 1.0)),
                        source=str(item.get("source") or ""),
                        digest=str(item.get("digest") or ""),
                        metadata=_mapping(item.get("metadata")),
                    )
                except (TypeError, ValueError):
                    continue
                self._relations[relation.relation_id] = relation

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps({
            "version": 1,
            "entities": [
                item.to_dict()
                for item in sorted(
                    self._entities.values(),
                    key=lambda value: value.entity_id,
                )
            ],
            "relations": [
                item.to_dict()
                for item in sorted(
                    self._relations.values(),
                    key=lambda value: value.relation_id,
                )
            ],
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n",
            encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = ["LocalProjectSemanticGraph"]
