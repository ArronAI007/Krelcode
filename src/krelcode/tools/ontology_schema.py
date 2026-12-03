"""Declarative ontology schemas and controlled migration state."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Mapping

from ..contracts.ontology import (
    OntologySchemaDefinition,
    OntologySchemaState,
    OntologySchemaStatus,
)
from krelcode.contracts.state_objects import SemanticEntityType, SemanticRelationType
from ..core.durable_files import atomic_write_text


def _schema(
    version: str,
    entity_types: tuple[SemanticEntityType, ...],
    relation_types: tuple[SemanticRelationType, ...],
    description: str,
) -> OntologySchemaDefinition:
    return OntologySchemaDefinition(
        version=version,
        entity_types=tuple(item.value for item in entity_types),
        relation_types=tuple(item.value for item in relation_types),
        description=description,
    )


ONTOLOGY_SCHEMAS: dict[str, OntologySchemaDefinition] = {
    "code-ontology-v1": _schema(
        "code-ontology-v1",
        (
            SemanticEntityType.REPOSITORY,
            SemanticEntityType.MODULE,
            SemanticEntityType.PACKAGE,
            SemanticEntityType.SERVICE,
            SemanticEntityType.API,
            SemanticEntityType.SYMBOL,
            SemanticEntityType.TEST,
            SemanticEntityType.DEPENDENCY,
            SemanticEntityType.ISSUE,
            SemanticEntityType.OWNERSHIP,
            SemanticEntityType.CHANGE,
        ),
        tuple(SemanticRelationType),
        "Code graph entities and relationships without document/rule anchors.",
    ),
    "code-ontology-v2": _schema(
        "code-ontology-v2",
        tuple(SemanticEntityType),
        tuple(SemanticRelationType),
        "Adds governed anchors and rule/Evidence contracts over the same graph types.",
    ),
}
DEFAULT_ONTOLOGY_VERSION = "code-ontology-v2"


class OntologySchemaError(ValueError):
    pass


class LocalOntologySchemaStore:
    def __init__(
        self,
        path: Path,
        *,
        default_version: str = DEFAULT_ONTOLOGY_VERSION,
    ) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._schemas = dict(ONTOLOGY_SCHEMAS)
        self._state = OntologySchemaState(
            current_version=default_version,
            status=OntologySchemaStatus.ACTIVE,
            updated_at=time.time(),
        )
        self._load()
        self.definition(self._state.current_version)

    @property
    def state(self) -> OntologySchemaState:
        with self._lock:
            return self._state

    def definition(self, version: str = "") -> OntologySchemaDefinition:
        selected = str(version or self.state.current_version)
        value = self._schemas.get(selected)
        if value is None:
            raise OntologySchemaError(f"未知 ontology schema: {selected}")
        _validate_schema(value)
        return value

    def migrate(self, target_version: str) -> OntologySchemaState:
        with self._lock:
            target = self.definition(target_version)
            if target.version == self._state.current_version:
                return self._state
            previous = self._state.current_version
            self._state = OntologySchemaState(
                current_version=target.version,
                previous_version=previous,
                status=OntologySchemaStatus.MIGRATED,
                updated_at=time.time(),
                metadata={
                    "from_digest": self.definition(previous).digest,
                    "to_digest": target.digest,
                },
            )
            self._save()
            return self._state

    def rollback(self) -> OntologySchemaState:
        with self._lock:
            previous = self._state.previous_version
            if not previous:
                raise OntologySchemaError("ontology schema 没有可回滚版本")
            current = self._state.current_version
            self._state = OntologySchemaState(
                current_version=previous,
                previous_version=current,
                status=OntologySchemaStatus.ROLLED_BACK,
                updated_at=time.time(),
                metadata={
                    "from_digest": self.definition(current).digest,
                    "to_digest": self.definition(previous).digest,
                },
            )
            self._save()
            return self._state

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise OntologySchemaError(
                "ontology schema state 无法读取") from exc
        if not isinstance(raw, Mapping):
            raise OntologySchemaError("ontology schema state 必须是对象")
        try:
            state = OntologySchemaState(
                current_version=str(raw.get("current_version") or ""),
                previous_version=str(raw.get("previous_version") or ""),
                status=str(raw.get("status") or "active"),
                updated_at=float(str(raw.get("updated_at") or 0.0)),
                metadata=_mapping(raw.get("metadata")),
            )
        except (TypeError, ValueError) as exc:
            raise OntologySchemaError("ontology schema state 无效") from exc
        self.definition(state.current_version)
        if state.previous_version:
            self.definition(state.previous_version)
        self._state = state

    def _save(self) -> None:
        atomic_write_text(
            self.path,
            json.dumps({
                "version": 1,
                "state": self._state.to_dict(),
            }, ensure_ascii=False, sort_keys=True) + "\n",
        )


def _validate_schema(schema: OntologySchemaDefinition) -> None:
    known_entities = {item.value for item in SemanticEntityType}
    known_relations = {item.value for item in SemanticRelationType}
    unknown_entities = set(schema.entity_types) - known_entities
    unknown_relations = set(schema.relation_types) - known_relations
    if unknown_entities or unknown_relations:
        raise OntologySchemaError(
            "ontology schema 引用了未知类型: "
            f"entities={sorted(unknown_entities)} "
            f"relations={sorted(unknown_relations)}")


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = [
    "DEFAULT_ONTOLOGY_VERSION",
    "LocalOntologySchemaStore",
    "ONTOLOGY_SCHEMAS",
    "OntologySchemaError",
]
