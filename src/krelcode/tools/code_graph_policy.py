"""Path and principal visibility for code-graph nodes and edges."""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence, TypeVar, cast

from ..contracts.state_objects import (
    ProjectSemanticEntity,
    ProjectSemanticRelation,
)

_SnapshotT = TypeVar("_SnapshotT")


@dataclass(frozen=True)
class CodeGraphPathRule:
    pattern: str
    allow: bool = True
    principals: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "pattern", str(self.pattern or "").strip())
        if not self.pattern:
            raise ValueError("code graph visibility rule 缺少 pattern")
        object.__setattr__(
            self,
            "principals",
            tuple(dict.fromkeys(
                str(item).strip()
                for item in self.principals
                if str(item).strip()
            )),
        )


@dataclass(frozen=True)
class CodeGraphVisibilityPolicy:
    default_allow: bool = True
    rules: tuple[CodeGraphPathRule, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "rules",
            tuple(
                item
                if isinstance(item, CodeGraphPathRule)
                else CodeGraphPathRule(
                    pattern=str(getattr(item, "pattern", "")),
                    allow=bool(getattr(item, "allow", True)),
                    principals=tuple(getattr(item, "principals", ())),
                )
                for item in self.rules
            ),
        )

    def allows(self, path: str, principal: str = "") -> bool:
        normalized = _normalize(path)
        identity = str(principal or "").strip()
        matched_allow = False
        for rule in self.rules:
            if not fnmatch.fnmatchcase(normalized, rule.pattern):
                continue
            if rule.allow:
                if rule.principals and identity not in rule.principals:
                    return False
                matched_allow = True
                continue
            if not rule.principals or identity in rule.principals:
                return False
        return matched_allow or self.default_allow

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> "CodeGraphVisibilityPolicy":
        raw_rules = value.get("rules")
        if raw_rules is None:
            raw_rules = ()
        if not isinstance(raw_rules, (list, tuple)):
            raise ValueError("code graph visibility rules 必须是数组")
        rules: list[CodeGraphPathRule] = []
        for raw in raw_rules:
            if not isinstance(raw, Mapping):
                raise ValueError("code graph visibility rule 必须是对象")
            principals = raw.get("principals", ())
            if isinstance(principals, str):
                principals = (principals,)
            if not isinstance(principals, (list, tuple)):
                raise ValueError(
                    "code graph visibility principals 必须是数组")
            rules.append(CodeGraphPathRule(
                pattern=str(raw.get("pattern") or ""),
                allow=bool(raw.get("allow", True)),
                principals=tuple(str(item) for item in principals),
            ))
        return cls(
            default_allow=bool(value.get("default_allow", True)),
            rules=tuple(rules),
        )


def load_code_graph_visibility_policy(
    path: Path,
) -> CodeGraphVisibilityPolicy:
    if not path.is_file():
        return CodeGraphVisibilityPolicy()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("code graph visibility policy 无法读取") from exc
    if not isinstance(raw, Mapping):
        raise ValueError("code graph visibility policy 必须是 JSON 对象")
    return CodeGraphVisibilityPolicy.from_mapping(raw)


def filter_code_graph(
    snapshot: _SnapshotT,
    policy: CodeGraphVisibilityPolicy,
    *,
    principal: str = "",
) -> _SnapshotT:
    """Return a snapshot-shaped object with invisible nodes and edges removed."""
    entities = tuple(getattr(snapshot, "entities", ()))
    relations = tuple(getattr(snapshot, "relations", ()))
    visible_entities = tuple(
        entity for entity in entities
        if policy.allows(_entity_path(entity), principal)
    )
    visible_ids = {entity.entity_id for entity in visible_entities}
    entity_by_id = {
        entity.entity_id: entity for entity in entities
    }
    visible_relations = tuple(
        relation for relation in relations
        if (
            relation.source_entity_id in visible_ids
            and relation.target_entity_id in visible_ids
            and policy.allows(_relation_path(relation, entity_by_id), principal)
        )
    )
    return _replace_snapshot(
        snapshot,
        entities=visible_entities,
        relations=visible_relations,
    )


def _replace_snapshot(
    snapshot: _SnapshotT,
    *,
    entities: Sequence[ProjectSemanticEntity],
    relations: Sequence[ProjectSemanticRelation],
) -> _SnapshotT:
    from dataclasses import replace

    return cast(_SnapshotT, replace(
        cast(Any, snapshot),
        entities=tuple(entities),
        relations=tuple(relations),
    ))


def _entity_path(entity: ProjectSemanticEntity) -> str:
    metadata = entity.metadata
    path = str(metadata.get("path") or entity.source or "")
    return _normalize(path)


def _relation_path(
    relation: ProjectSemanticRelation,
    entity_by_id: Mapping[str, ProjectSemanticEntity],
) -> str:
    metadata = relation.metadata
    path = str(metadata.get("path") or "").strip()
    if path:
        return _normalize(path)
    source = entity_by_id.get(relation.source_entity_id)
    return _entity_path(source) if source is not None else _normalize(
        relation.source)


def _normalize(path: str) -> str:
    value = str(path or "").replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value


__all__ = [
    "CodeGraphPathRule",
    "CodeGraphVisibilityPolicy",
    "filter_code_graph",
    "load_code_graph_visibility_policy",
]
