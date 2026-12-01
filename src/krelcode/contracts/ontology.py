"""Versioned ontology schema and deterministic rule contracts."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping


class OntologySchemaStatus(str, Enum):
    ACTIVE = "active"
    MIGRATED = "migrated"
    ROLLED_BACK = "rolled_back"
    DEGRADED = "degraded"


class OntologyRuleKind(str, Enum):
    IMPACT_PATHS_HAVE_EVIDENCE = "impact_paths_have_evidence"
    CHANGED_SYMBOL_HAS_TEST = "changed_symbol_has_test"
    INTERNAL_IMPORTS_RESOLVE = "internal_imports_resolve"


class OntologyRuleStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class OntologySchemaDefinition:
    version: str
    entity_types: tuple[str, ...]
    relation_types: tuple[str, ...]
    description: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "version", str(self.version or "").strip())
        if not self.version:
            raise ValueError("ontology schema version 不能为空")
        object.__setattr__(
            self,
            "entity_types",
            tuple(dict.fromkeys(str(item) for item in self.entity_types)),
        )
        object.__setattr__(
            self,
            "relation_types",
            tuple(dict.fromkeys(str(item) for item in self.relation_types)),
        )

    @property
    def digest(self) -> str:
        payload = json.dumps({
            "version": self.version,
            "entity_types": list(self.entity_types),
            "relation_types": list(self.relation_types),
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "entity_types": list(self.entity_types),
            "relation_types": list(self.relation_types),
            "description": self.description,
            "digest": self.digest,
        }


@dataclass(frozen=True)
class OntologySchemaState:
    current_version: str
    previous_version: str = ""
    status: OntologySchemaStatus | str = OntologySchemaStatus.ACTIVE
    updated_at: float = 0.0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "current_version", str(self.current_version or "").strip())
        object.__setattr__(
            self, "previous_version", str(self.previous_version or "").strip())
        if not self.current_version:
            raise ValueError("ontology current_version 不能为空")
        object.__setattr__(self, "status", OntologySchemaStatus(self.status))
        object.__setattr__(self, "updated_at", max(0.0, float(self.updated_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "current_version": self.current_version,
            "previous_version": self.previous_version,
            "status": OntologySchemaStatus(self.status).value,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class OntologyRuleContract:
    rule_id: str
    kind: OntologyRuleKind | str
    version: str = "1"
    enabled: bool = True
    owner: str = ""
    source: str = ""
    digest: str = ""
    description: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("rule_id", "version", "owner", "source", "digest"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.rule_id or not self.version:
            raise ValueError("ontology rule 缺少 rule_id/version")
        object.__setattr__(self, "kind", OntologyRuleKind(self.kind))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class OntologyRuleResult:
    rule_id: str
    status: OntologyRuleStatus | str
    statement: str
    evidence_ids: tuple[str, ...] = ()
    unknown_reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "rule_id", str(self.rule_id or "").strip())
        object.__setattr__(self, "status", OntologyRuleStatus(self.status))
        object.__setattr__(self, "statement", str(self.statement or "").strip())
        object.__setattr__(
            self,
            "evidence_ids",
            tuple(dict.fromkeys(
                str(item) for item in self.evidence_ids if str(item)
            )),
        )
        object.__setattr__(
            self, "unknown_reason", str(self.unknown_reason or "").strip())

    def to_dict(self) -> dict[str, object]:
        return {
            "rule_id": self.rule_id,
            "status": OntologyRuleStatus(self.status).value,
            "statement": self.statement,
            "evidence_ids": list(self.evidence_ids),
            "unknown_reason": self.unknown_reason,
        }


@dataclass(frozen=True)
class OntologyEvidence:
    evidence_id: str
    kind: str
    statement: str
    source: str = ""
    line: int = 0
    digest: str = ""
    confidence: float = 1.0
    relation_ids: tuple[str, ...] = ()
    rule_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("evidence_id", "kind", "statement", "source", "digest", "rule_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.evidence_id or not self.kind or not self.statement:
            raise ValueError("ontology evidence 缺少 id/kind/statement")
        object.__setattr__(self, "line", max(0, int(self.line)))
        object.__setattr__(
            self,
            "confidence",
            max(0.0, min(1.0, float(self.confidence))),
        )
        object.__setattr__(
            self,
            "relation_ids",
            tuple(dict.fromkeys(
                str(item) for item in self.relation_ids if str(item)
            )),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "evidence_id": self.evidence_id,
            "kind": self.kind,
            "statement": self.statement,
            "source": self.source,
            "line": self.line,
            "digest": self.digest,
            "confidence": self.confidence,
            "relation_ids": list(self.relation_ids),
            "rule_id": self.rule_id,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CodeEntityAnchor:
    entity_id: str
    entity_type: str
    source: str = ""
    line: int = 0
    confidence: float = 1.0
    basis: str = "declared"

    def __post_init__(self) -> None:
        for name in ("entity_id", "entity_type", "source", "basis"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.entity_id or not self.entity_type:
            raise ValueError("code entity anchor 缺少 entity_id/entity_type")
        object.__setattr__(self, "line", max(0, int(self.line)))
        object.__setattr__(
            self,
            "confidence",
            max(0.0, min(1.0, float(self.confidence))),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "entity_id": self.entity_id,
            "entity_type": self.entity_type,
            "source": self.source,
            "line": self.line,
            "confidence": self.confidence,
            "basis": self.basis,
        }


def ontology_timestamp() -> float:
    return time.time()


__all__ = [
    "CodeEntityAnchor",
    "OntologyEvidence",
    "OntologyRuleContract",
    "OntologyRuleKind",
    "OntologyRuleResult",
    "OntologyRuleStatus",
    "OntologySchemaDefinition",
    "OntologySchemaState",
    "OntologySchemaStatus",
    "ontology_timestamp",
]
