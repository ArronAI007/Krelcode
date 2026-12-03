"""Serializable code-graph snapshots, coverage and impact records."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from krelcode.contracts.state_objects import StateScope
from krelcode.contracts.state_semantics import ProjectSemanticEntity, ProjectSemanticRelation
from ..contracts.derived_view import (
    DerivedViewKind,
    DerivedViewStatus,
    DerivedViewWatermark,
)
from .code_graph_parsing import CodeGraphFile, CodeGraphIssue


@dataclass(frozen=True)
class CodeGraphCoverage:
    files_seen: int = 0
    files_indexed: int = 0
    parse_failures: int = 0
    entities: int = 0
    relations: int = 0
    imports_total: int = 0
    imports_resolved: int = 0
    imports_external: int = 0
    imports_unresolved: int = 0
    references_total: int = 0
    references_resolved: int = 0
    references_ambiguous: int = 0
    references_unresolved: int = 0
    tests_total: int = 0
    tests_linked: int = 0
    orphan_entities: int = 0
    edged_evidence_complete: int = 0
    edged_evidence_incomplete: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "files_seen": self.files_seen,
            "files_indexed": self.files_indexed,
            "parse_failures": self.parse_failures,
            "entities": self.entities,
            "relations": self.relations,
            "imports_total": self.imports_total,
            "imports_resolved": self.imports_resolved,
            "imports_external": self.imports_external,
            "imports_unresolved": self.imports_unresolved,
            "references_total": self.references_total,
            "references_resolved": self.references_resolved,
            "references_ambiguous": self.references_ambiguous,
            "references_unresolved": self.references_unresolved,
            "tests_total": self.tests_total,
            "tests_linked": self.tests_linked,
            "orphan_entities": self.orphan_entities,
            "edged_evidence_complete": self.edged_evidence_complete,
            "edged_evidence_incomplete": self.edged_evidence_incomplete,
            "import_resolution_rate": _rate(
                self.imports_resolved,
                self.imports_resolved + self.imports_unresolved,
            ),
            "reference_resolution_rate": _rate(
                self.references_resolved,
                self.references_resolved
                + self.references_ambiguous
                + self.references_unresolved,
            ),
            "test_link_rate": _rate(self.tests_linked, self.tests_total),
            "orphan_rate": _rate(self.orphan_entities, self.entities),
            "edge_evidence_rate": _rate(
                self.edged_evidence_complete,
                self.edged_evidence_complete
                + self.edged_evidence_incomplete,
            ),
        }


@dataclass(frozen=True)
class CodeGraphSnapshot:
    files: tuple[CodeGraphFile, ...]
    entities: tuple[ProjectSemanticEntity, ...]
    relations: tuple[ProjectSemanticRelation, ...]
    parsed_files: int
    reused_files: int
    removed_files: int
    graph_digest: str
    generation: int = 0
    previous_generation: int = 0
    ontology_version: str = ""
    ontology_schema_digest: str = ""
    extractor_versions: tuple[str, ...] = ()
    coverage: CodeGraphCoverage = field(default_factory=CodeGraphCoverage)
    issues: tuple[CodeGraphIssue, ...] = ()
    source_updated_at: float = 0.0
    indexed_at: float = 0.0


@dataclass(frozen=True)
class ImpactPathStep:
    relation_id: str
    relation_type: str
    source_entity_id: str
    target_entity_id: str
    evidence_source: str
    evidence_line: int
    evidence_digest: str
    confidence: float

    def to_dict(self) -> dict[str, object]:
        return {
            "relation_id": self.relation_id,
            "relation_type": self.relation_type,
            "source_entity_id": self.source_entity_id,
            "target_entity_id": self.target_entity_id,
            "evidence_source": self.evidence_source,
            "evidence_line": self.evidence_line,
            "evidence_digest": self.evidence_digest,
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class ImpactRecord:
    entity: ProjectSemanticEntity
    depth: int
    relation_type: str
    via_entity_id: str
    path: tuple[ImpactPathStep, ...] = ()


def snapshot_to_dict(snapshot: CodeGraphSnapshot) -> dict[str, object]:
    return {
        "generation": snapshot.generation,
        "previous_generation": snapshot.previous_generation,
        "graph_digest": snapshot.graph_digest,
        "ontology_version": snapshot.ontology_version,
        "ontology_schema_digest": snapshot.ontology_schema_digest,
        "extractor_versions": list(snapshot.extractor_versions),
        "coverage": snapshot.coverage.to_dict(),
        "issues": [
            {
                "code": item.code,
                "path": item.path,
                "detail": item.detail,
            }
            for item in snapshot.issues
        ],
        "source_updated_at": snapshot.source_updated_at,
        "indexed_at": snapshot.indexed_at,
        "entities": [item.to_dict() for item in snapshot.entities],
        "relations": [item.to_dict() for item in snapshot.relations],
    }


def snapshot_from_dict(raw: Mapping[str, object]) -> CodeGraphSnapshot:
    entities = tuple(
        ProjectSemanticEntity(
            entity_id=str(item.get("entity_id") or ""),
            entity_type=str(item.get("entity_type") or ""),
            name=str(item.get("name") or ""),
            scope=str(item.get("scope") or StateScope.PROJECT.value),
            tenant_id=str(item.get("tenant_id") or ""),
            project_id=str(item.get("project_id") or ""),
            source=str(item.get("source") or ""),
            version=str(item.get("version") or ""),
            digest=str(item.get("digest") or ""),
            status=str(item.get("status") or "active"),
            metadata=_mapping(item.get("metadata")),
        )
        for item in _mappings(raw.get("entities"))
    )
    relations = tuple(
        ProjectSemanticRelation(
            relation_id=str(item.get("relation_id") or ""),
            relation_type=str(item.get("relation_type") or ""),
            source_entity_id=str(item.get("source_entity_id") or ""),
            target_entity_id=str(item.get("target_entity_id") or ""),
            confidence=_float(item.get("confidence"), 1.0),
            source=str(item.get("source") or ""),
            digest=str(item.get("digest") or ""),
            metadata=_mapping(item.get("metadata")),
        )
        for item in _mappings(raw.get("relations"))
    )
    return CodeGraphSnapshot(
        files=(),
        entities=entities,
        relations=relations,
        parsed_files=0,
        reused_files=0,
        removed_files=0,
        graph_digest=str(raw.get("graph_digest") or ""),
        generation=max(0, _int(raw.get("generation"))),
        previous_generation=max(0, _int(raw.get("previous_generation"))),
        ontology_version=str(raw.get("ontology_version") or ""),
        ontology_schema_digest=str(
            raw.get("ontology_schema_digest") or ""),
        extractor_versions=_string_tuple(raw.get("extractor_versions")),
        coverage=coverage_from_dict(raw.get("coverage")),
        issues=tuple(
            CodeGraphIssue(
                code=str(item.get("code") or "unknown"),
                path=str(item.get("path") or ""),
                detail=str(item.get("detail") or ""),
            )
            for item in _mappings(raw.get("issues"))
        ),
        source_updated_at=_float(raw.get("source_updated_at"), 0.0),
        indexed_at=_float(raw.get("indexed_at"), 0.0),
    )


def coverage_from_dict(value: object) -> CodeGraphCoverage:
    raw = value if isinstance(value, Mapping) else {}
    return CodeGraphCoverage(
        files_seen=_int(raw.get("files_seen")),
        files_indexed=_int(raw.get("files_indexed")),
        parse_failures=_int(raw.get("parse_failures")),
        entities=_int(raw.get("entities")),
        relations=_int(raw.get("relations")),
        imports_total=_int(raw.get("imports_total")),
        imports_resolved=_int(raw.get("imports_resolved")),
        imports_external=_int(raw.get("imports_external")),
        imports_unresolved=_int(raw.get("imports_unresolved")),
        references_total=_int(raw.get("references_total")),
        references_resolved=_int(raw.get("references_resolved")),
        references_ambiguous=_int(raw.get("references_ambiguous")),
        references_unresolved=_int(raw.get("references_unresolved")),
        tests_total=_int(raw.get("tests_total")),
        tests_linked=_int(raw.get("tests_linked")),
        orphan_entities=_int(raw.get("orphan_entities")),
        edged_evidence_complete=_int(raw.get("edged_evidence_complete")),
        edged_evidence_incomplete=_int(raw.get("edged_evidence_incomplete")),
    )


def code_graph_derived_view(
    snapshot: CodeGraphSnapshot,
    *,
    workspace_root: Path,
    status: DerivedViewStatus,
) -> DerivedViewWatermark:
    return DerivedViewWatermark(
        view_id=f"code-graph:{workspace_root.resolve()}",
        kind=DerivedViewKind.CODE_GRAPH,
        status=status,
        generation=snapshot.generation,
        previous_generation=snapshot.previous_generation,
        source_watermark=snapshot.graph_digest,
        source_digest=snapshot.graph_digest,
        builder_version=",".join(snapshot.extractor_versions),
        ontology_version=snapshot.ontology_version,
        source_updated_at=snapshot.source_updated_at,
        indexed_at=snapshot.indexed_at,
        items_indexed=len(snapshot.entities),
        metadata={
            "relations": len(snapshot.relations),
            "issues": len(snapshot.issues),
            "coverage": snapshot.coverage.to_dict(),
        },
    )


def _mappings(value: object) -> tuple[Mapping[str, object], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, Mapping))


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _string_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(item) for item in value if isinstance(item, str))


def _int(value: object) -> int:
    try:
        return int(str(value or "0"))
    except (TypeError, ValueError):
        return 0


def _float(value: object, default: float) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _rate(numerator: int, denominator: int) -> float:
    return round(
        numerator / denominator if denominator > 0 else 1.0,
        4,
    )


__all__ = [
    "CodeGraphCoverage",
    "CodeGraphSnapshot",
    "ImpactPathStep",
    "ImpactRecord",
    "coverage_from_dict",
    "code_graph_derived_view",
    "snapshot_from_dict",
    "snapshot_to_dict",
]
