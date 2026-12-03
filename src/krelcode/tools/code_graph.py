"""Incremental code graph extraction and impact traversal.

Python definitions/imports come from ``ast``. JavaScript and TypeScript symbols
use repository symbol parsing (tree-sitter when installed, regex fallback), with
bounded import scanning. LSP references are optional query-time enrichment and
are only requested for an explicit impact-analysis target.
"""
from __future__ import annotations


from ..core.layout import WorkspaceLayout
import hashlib
import json
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Sequence

from krelcode.contracts.state_objects import SemanticEntityType, SemanticRelationType, StateScope
from krelcode.contracts.state_semantics import ProjectSemanticEntity, ProjectSemanticRelation
from ..contracts.ontology import OntologySchemaStatus
from ..contracts.derived_view import DerivedViewStatus, DerivedViewWatermark
from ..core.durable_files import atomic_write_text
from .paths import (
    read_text_file_with_snapshot,
    safe_file_in_workspace,
)
from .repo_index import IndexFingerprint, iter_source_files
from .code_graph_parsing import (
    CodeGraphFile,
    CodeGraphIssue,
    add_graph_relation as _add_relation,
    code_entity_id as _entity_id,
    dependency_name as _dependency_name,
    parse_code_file,
    without_source_suffix as _without_source_suffix,
)
from .code_graph_models import (
    CodeGraphCoverage,
    CodeGraphSnapshot,
    ImpactPathStep,
    ImpactRecord,
    code_graph_derived_view,
    snapshot_from_dict as _snapshot_from_dict,
    snapshot_to_dict as _snapshot_to_dict,
)
from .ontology_schema import LocalOntologySchemaStore

code_entity_id = _entity_id


class CodeGraphIndex:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._files: dict[str, CodeGraphFile] = {}
        self._active: CodeGraphSnapshot | None = None
        self._previous: CodeGraphSnapshot | None = None
        self._state_path: Path | None = None
        self._ontology_store: LocalOntologySchemaStore | None = None
        self._status = "empty"

    def clear(self) -> None:
        with self._lock:
            self._files.clear()
            self._active = None
            self._previous = None
            self._state_path = None
            self._ontology_store = None
            self._status = "empty"

    def build(self, workspace_root: Path) -> CodeGraphSnapshot:
        root = workspace_root.resolve()
        parsed = 0
        reused = 0
        files_seen = 0
        issues: list[CodeGraphIssue] = []
        seen: set[str] = set()
        with self._lock:
            self._load_if_needed(root)
            for path in iter_source_files(root, root):
                files_seen += 1
                try:
                    resolved = path.resolve(strict=True)
                    before = IndexFingerprint.from_stat(resolved.stat())
                    relative = resolved.relative_to(root).as_posix()
                except (OSError, RuntimeError, ValueError):
                    issues.append(CodeGraphIssue(
                        code="file-identity-failed",
                        path=str(path),
                    ))
                    continue
                cached = self._files.get(relative)
                if cached is not None and cached.fingerprint == before:
                    seen.add(relative)
                    reused += 1
                    continue
                try:
                    source, _ = read_text_file_with_snapshot(resolved)
                    after = IndexFingerprint.from_stat(resolved.stat())
                except (OSError, RuntimeError, ValueError):
                    if cached is not None:
                        seen.add(relative)
                        reused += 1
                    issues.append(CodeGraphIssue(
                        code="file-read-failed",
                        path=relative,
                    ))
                    continue
                if before != after or not safe_file_in_workspace(resolved, root):
                    if cached is not None:
                        seen.add(relative)
                        reused += 1
                    issues.append(CodeGraphIssue(
                        code="file-changed-during-read",
                        path=relative,
                    ))
                    continue
                parsed_file = parse_code_file(
                    relative_path=relative,
                    source=source,
                    workspace_root=root,
                    fingerprint=after,
                )
                self._files[relative] = parsed_file
                issues.extend(parsed_file.issues)
                seen.add(relative)
                parsed += 1
            removed = tuple(
                relative for relative in self._files
                if relative not in seen
            )
            for relative in removed:
                self._files.pop(relative, None)
            snapshot = self._link_files(
                root,
                files_seen=files_seen,
                issues=tuple(issues),
            )
            schema = (
                self._ontology_store.definition()
                if self._ontology_store is not None
                else None
            )
            extractor_versions = tuple(sorted({
                item.extractor_version
                for item in snapshot.files
                if item.extractor_version
            }))
            publication_digest = hashlib.sha256(
                (
                    snapshot.graph_digest
                    + "\0"
                    + (schema.digest if schema is not None else "")
                    + "\0"
                    + "\0".join(extractor_versions)
                ).encode("utf-8")
            ).hexdigest()
            prepared = CodeGraphSnapshot(
                files=snapshot.files,
                entities=snapshot.entities,
                relations=snapshot.relations,
                parsed_files=parsed,
                reused_files=reused,
                removed_files=len(removed),
                graph_digest=publication_digest,
                ontology_version=(
                    schema.version if schema is not None else ""),
                ontology_schema_digest=(
                    schema.digest if schema is not None else ""),
                extractor_versions=extractor_versions,
                coverage=snapshot.coverage,
                issues=snapshot.issues,
                source_updated_at=snapshot.source_updated_at,
                indexed_at=time.time(),
            )
            self._publish(root, prepared)
            return self._active or prepared

    def analyze(self, workspace_root: Path) -> CodeGraphSnapshot:
        with self._lock:
            self._load_if_needed(workspace_root.resolve())
            if self._status == "rolled_back" and self._active is not None:
                return self._active
        return self.build(workspace_root)

    def load(self, workspace_root: Path) -> CodeGraphSnapshot:
        with self._lock:
            self._load_if_needed(workspace_root.resolve())
            if self._active is None:
                return self.build(workspace_root)
            return self._active

    def rollback(self, workspace_root: Path) -> CodeGraphSnapshot:
        with self._lock:
            self._load_if_needed(workspace_root.resolve())
            if self._active is None or self._previous is None:
                raise ValueError("code graph 没有可回滚的上一代")
            self._active, self._previous = self._previous, self._active
            self._status = "rolled_back"
            self._save_state()
            return self._active

    def state(self) -> dict[str, object]:
        return {
            "status": self._status,
            "active_generation": (
                self._active.generation if self._active is not None else 0),
            "previous_generation": (
                self._previous.generation if self._previous is not None else 0),
            "state_path": str(self._state_path or ""),
            "ontology_version": (
                self._ontology_store.state.current_version
                if self._ontology_store is not None else ""),
            "ontology_previous_version": (
                self._ontology_store.state.previous_version
                if self._ontology_store is not None else ""),
            "ontology_schema_digest": (
                self._ontology_store.definition().digest
                if self._ontology_store is not None else ""),
            "extractor_versions": (
                list(self._active.extractor_versions)
                if self._active is not None else []),
        }

    def derived_view_watermark(
        self,
        workspace_root: Path,
    ) -> DerivedViewWatermark:
        with self._lock:
            self._load_if_needed(workspace_root.resolve())
            snapshot = self._active
            if snapshot is None:
                snapshot = self.build(workspace_root)
            status = {
                "ready": DerivedViewStatus.READY,
                "rolled_back": DerivedViewStatus.ROLLED_BACK,
                "schema_migrated": DerivedViewStatus.STALE,
                "schema_rolled_back": DerivedViewStatus.STALE,
                "degraded": DerivedViewStatus.DEGRADED,
                "empty": DerivedViewStatus.EMPTY,
            }.get(self._status, DerivedViewStatus.DEGRADED)
            return code_graph_derived_view(
                snapshot,
                workspace_root=workspace_root,
                status=status,
            )

    def schema_state(self, workspace_root: Path) -> dict[str, object]:
        with self._lock:
            self._load_if_needed(workspace_root.resolve())
            store = self._ontology_store
            if store is None:
                return {"status": "unavailable"}
            return {
                "current_version": store.state.current_version,
                "previous_version": store.state.previous_version,
                "status": OntologySchemaStatus(store.state.status).value,
                "schema_digest": store.definition().digest,
            }

    def migrate_schema(
        self,
        workspace_root: Path,
        target_version: str,
    ) -> dict[str, object]:
        with self._lock:
            self._load_if_needed(workspace_root.resolve())
            store = self._ontology_store
            if store is None:
                raise ValueError("ontology schema store 不可用")
            state = store.migrate(target_version)
            self._status = "schema_migrated"
            self._save_state()
            return {
                "current_version": state.current_version,
                "previous_version": state.previous_version,
                "status": OntologySchemaStatus(state.status).value,
                "schema_digest": store.definition().digest,
            }

    def rollback_schema(
        self,
        workspace_root: Path,
    ) -> dict[str, object]:
        with self._lock:
            self._load_if_needed(workspace_root.resolve())
            store = self._ontology_store
            if store is None:
                raise ValueError("ontology schema store 不可用")
            state = store.rollback()
            self._status = "schema_rolled_back"
            self._save_state()
            return {
                "current_version": state.current_version,
                "previous_version": state.previous_version,
                "status": OntologySchemaStatus(state.status).value,
                "schema_digest": store.definition().digest,
            }

    def _publish(self, root: Path, candidate: CodeGraphSnapshot) -> None:
        current = self._active
        if current is None:
            active = replace(candidate, generation=1)
        elif current.graph_digest == candidate.graph_digest:
            active = replace(
                candidate,
                generation=current.generation,
                previous_generation=current.previous_generation,
            )
        else:
            active = replace(
                candidate,
                generation=current.generation + 1,
                previous_generation=current.generation,
            )
            self._previous = current
        self._active = active
        self._status = "ready"
        self._save_state()

    def _load_if_needed(self, root: Path) -> None:
        state_path = WorkspaceLayout.for_workspace(root).code_graph_index
        if self._state_path == state_path:
            return
        self._state_path = state_path
        self._ontology_store = LocalOntologySchemaStore(
            WorkspaceLayout.for_workspace(root).ontology_schema)
        self._active = None
        self._previous = None
        self._status = "empty"
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            self._status = "degraded"
            return
        if not isinstance(raw, Mapping):
            self._status = "degraded"
            return
        active = raw.get("active")
        previous = raw.get("previous")
        self._active = (
            _snapshot_from_dict(active)
            if isinstance(active, Mapping) else None)
        self._previous = (
            _snapshot_from_dict(previous)
            if isinstance(previous, Mapping) else None)
        self._status = str(raw.get("status") or "ready")

    def _save_state(self) -> None:
        if self._state_path is None:
            return
        atomic_write_text(
            self._state_path,
            json.dumps({
                "version": 1,
                "status": self._status,
            "active": (
                    _snapshot_to_dict(self._active)
                    if self._active is not None else None
                ),
                "previous": (
                    _snapshot_to_dict(self._previous)
                    if self._previous is not None else None
                ),
            }, ensure_ascii=False, sort_keys=True, default=str) + "\n",
        )

    def _link_files(
        self,
        root: Path,
        *,
        files_seen: int,
        issues: tuple[CodeGraphIssue, ...],
    ) -> CodeGraphSnapshot:
        files = tuple(sorted(self._files.values(), key=lambda item: item.relative_path))
        repository = ProjectSemanticEntity(
            entity_id=_entity_id("repository", root.name),
            entity_type=SemanticEntityType.REPOSITORY,
            name=root.name or "workspace",
            scope=StateScope.PROJECT,
            project_id=str(root),
            source=str(root),
            metadata={"path": "."},
        )
        entities: dict[str, ProjectSemanticEntity] = {
            repository.entity_id: repository,
        }
        relations: dict[str, ProjectSemanticRelation] = {}
        for item in files:
            entities[item.module.entity_id] = item.module
            _add_relation(
                relations,
                repository.entity_id,
                item.module.entity_id,
                SemanticRelationType.CONTAINS,
                source_path=item.relative_path,
                line=1,
                digest=item.digest,
                backend="module",
            )
            for entity in item.entities:
                entities[entity.entity_id] = entity
            for relation in item.relations:
                relations[relation.relation_id] = relation

        module_index: dict[str, str] = {}
        for item in files:
            module_index[item.module.name] = item.module.entity_id
            module_index[str(
                item.module.metadata.get("module_name") or "")] = (
                    item.module.entity_id)
            module_index[item.relative_path] = item.module.entity_id
            module_index[_without_source_suffix(item.relative_path)] = (
                item.module.entity_id)
        symbol_index: dict[str, list[ProjectSemanticEntity]] = {}
        for entity in entities.values():
            if entity.entity_type in {
                SemanticEntityType.SYMBOL,
                SemanticEntityType.TEST,
            }:
                symbol_index.setdefault(entity.name, []).append(entity)

        dependency_entities: dict[str, ProjectSemanticEntity] = {}
        imports_resolved = 0
        imports_external = 0
        imports_unresolved = 0
        for item in files:
            for imported in item.imports:
                target = _resolve_import(imported.target, module_index)
                if target:
                    imports_resolved += 1
                    _add_relation(
                        relations,
                        item.module.entity_id,
                        target,
                        SemanticRelationType.IMPORTS,
                        source_path=item.relative_path,
                        line=imported.line,
                        digest=item.digest,
                        backend="imports",
                    )
                    continue
                if imported.internal:
                    imports_unresolved += 1
                    continue
                dependency_name = _dependency_name(imported.target)
                if not dependency_name:
                    imports_unresolved += 1
                    continue
                imports_external += 1
                dependency = dependency_entities.get(dependency_name)
                if dependency is None:
                    dependency = ProjectSemanticEntity(
                        entity_id=_entity_id("dependency", dependency_name),
                        entity_type=SemanticEntityType.DEPENDENCY,
                        name=dependency_name,
                        scope=StateScope.PROJECT,
                        project_id=str(root),
                        source=item.relative_path,
                    )
                    dependency_entities[dependency_name] = dependency
                _add_relation(
                    relations,
                    item.module.entity_id,
                    dependency.entity_id,
                    SemanticRelationType.DEPENDS_ON,
                    source_path=item.relative_path,
                    line=imported.line,
                    digest=item.digest,
                    backend="imports",
                )
        entities.update(dependency_entities)

        references_resolved = 0
        references_ambiguous = 0
        references_unresolved = 0
        tests_linked = 0
        tests_total = 0
        for item in files:
            for reference in item.references:
                target, resolution = _resolve_symbol_status(
                    reference.name,
                    reference.source_id,
                    symbol_index,
                    entities,
                )
                if resolution == "resolved":
                    references_resolved += 1
                elif resolution == "ambiguous":
                    references_ambiguous += 1
                else:
                    references_unresolved += 1
                if target and target != reference.source_id:
                    _add_relation(
                        relations,
                        reference.source_id,
                        target,
                        SemanticRelationType.REFERENCES,
                        confidence=0.8,
                        source_path=item.relative_path,
                        line=reference.line,
                        digest=item.digest,
                        backend="syntax-reference",
                    )
            for entity in item.entities:
                if entity.entity_type is not SemanticEntityType.TEST:
                    continue
                tests_total += 1
                target_name = entity.name[5:] if entity.name.startswith("test_") else ""
                target, _ = _resolve_symbol_status(
                    target_name, entity.entity_id, symbol_index, entities)
                if target and target != entity.entity_id:
                    tests_linked += 1
                    _add_relation(
                        relations,
                        entity.entity_id,
                        target,
                        SemanticRelationType.VERIFIES,
                        confidence=0.6,
                        source_path=entity.source,
                        line=_metadata_int(entity.metadata.get("line")),
                        digest=entity.digest,
                        backend="test-name",
                    )

        ordered_entities = tuple(sorted(
            entities.values(), key=lambda item: item.entity_id))
        ordered_relations = tuple(sorted(
            relations.values(), key=lambda item: item.relation_id))
        linked_ids = {
            item.source_entity_id for item in ordered_relations
        } | {
            item.target_entity_id for item in ordered_relations
        }
        orphan_entities = sum(
            1 for item in ordered_entities
            if item.entity_id not in linked_ids
        )
        evidence_complete = sum(
            1 for item in ordered_relations
            if (
                str(item.metadata.get("path") or "")
                and _metadata_int(item.metadata.get("line")) > 0
                and bool(item.digest)
            )
        )
        evidence_incomplete = len(ordered_relations) - evidence_complete
        coverage = CodeGraphCoverage(
            files_seen=files_seen,
            files_indexed=len(files),
            parse_failures=sum(
                1 for item in issues if item.code == "parse-error"),
            entities=len(ordered_entities),
            relations=len(ordered_relations),
            imports_total=sum(len(item.imports) for item in files),
            imports_resolved=imports_resolved,
            imports_external=imports_external,
            imports_unresolved=imports_unresolved,
            references_total=sum(len(item.references) for item in files),
            references_resolved=references_resolved,
            references_ambiguous=references_ambiguous,
            references_unresolved=references_unresolved,
            tests_total=tests_total,
            tests_linked=tests_linked,
            orphan_entities=orphan_entities,
            edged_evidence_complete=evidence_complete,
            edged_evidence_incomplete=evidence_incomplete,
        )
        digest = hashlib.sha256()
        for entity_item in ordered_entities:
            digest.update(
                f"E:{entity_item.entity_id}:{entity_item.digest}\n".encode())
        for relation_item in ordered_relations:
            digest.update(
                f"R:{relation_item.source_entity_id}:"
                f"{SemanticRelationType(relation_item.relation_type).value}:"
                f"{relation_item.target_entity_id}\n".encode())
        return CodeGraphSnapshot(
            files=files,
            entities=ordered_entities,
            relations=ordered_relations,
            parsed_files=0,
            reused_files=0,
            removed_files=0,
            graph_digest=digest.hexdigest(),
            coverage=coverage,
            issues=issues,
            source_updated_at=max(
                (item.fingerprint.mtime_ns / 1_000_000_000
                 for item in files),
                default=0.0,
            ),
            indexed_at=time.time(),
        )


def impacted_entities(
    snapshot: CodeGraphSnapshot,
    target_ids: Sequence[str],
    *,
    max_depth: int = 3,
) -> tuple[ImpactRecord, ...]:
    entity_by_id = {
        entity.entity_id: entity for entity in snapshot.entities
    }
    incoming: dict[str, list[ProjectSemanticRelation]] = {}
    for relation in snapshot.relations:
        if relation.relation_type is SemanticRelationType.CONTAINS:
            continue
        incoming.setdefault(relation.target_entity_id, []).append(relation)
    start = set(target_ids)
    for entity in snapshot.entities:
        if (
            entity.entity_type is SemanticEntityType.MODULE
            and entity.entity_id in start
        ):
            for relation in snapshot.relations:
                if (
                    relation.relation_type is SemanticRelationType.CONTAINS
                    and relation.source_entity_id == entity.entity_id
                ):
                    start.add(relation.target_entity_id)
    queue = deque((entity_id, 0) for entity_id in start)
    seen = set(start)
    paths: dict[str, tuple[ImpactPathStep, ...]] = {
        entity_id: () for entity_id in start
    }
    output: list[ImpactRecord] = []
    while queue:
        target_id, depth = queue.popleft()
        if depth >= max(1, int(max_depth)):
            continue
        for relation in incoming.get(target_id, ()):
            source_id = relation.source_entity_id
            if source_id in seen:
                continue
            source = entity_by_id.get(source_id)
            if source is None:
                continue
            seen.add(source_id)
            edge_path = paths.get(target_id, ()) + (
                _impact_path_step(relation),
            )
            paths[source_id] = edge_path
            output.append(ImpactRecord(
                entity=source,
                depth=depth + 1,
                relation_type=SemanticRelationType(
                    relation.relation_type).value,
                via_entity_id=target_id,
                path=edge_path,
            ))
            queue.append((source_id, depth + 1))
    return tuple(sorted(
        output,
        key=lambda item: (
            item.depth,
            SemanticEntityType(item.entity.entity_type).value,
            item.entity.name,
        ),
    ))


def _resolve_import(
    imported: str,
    module_index: Mapping[str, str],
) -> str:
    value = imported.strip()
    if not value:
        return ""
    direct = module_index.get(value)
    if direct:
        return direct
    normalized = value.replace("\\", "/")
    normalized = _without_source_suffix(normalized)
    return module_index.get(normalized, "")


def _impact_path_step(
    relation: ProjectSemanticRelation,
) -> ImpactPathStep:
    metadata = relation.metadata
    return ImpactPathStep(
        relation_id=relation.relation_id,
        relation_type=SemanticRelationType(relation.relation_type).value,
        source_entity_id=relation.source_entity_id,
        target_entity_id=relation.target_entity_id,
        evidence_source=str(metadata.get("path") or relation.source or ""),
        evidence_line=_metadata_int(metadata.get("line")),
        evidence_digest=relation.digest,
        confidence=relation.confidence,
    )


def _resolve_symbol_status(
    name: str,
    source_id: str,
    index: Mapping[str, Sequence[ProjectSemanticEntity]],
    entities: Mapping[str, ProjectSemanticEntity],
) -> tuple[str, str]:
    if not name:
        return "", "unresolved"
    candidates = tuple(index.get(name, ()))
    if not candidates:
        return "", "unresolved"
    source = entities.get(source_id)
    if source is not None:
        same_file = tuple(
            item for item in candidates if item.source == source.source)
        if len(same_file) == 1:
            return same_file[0].entity_id, "resolved"
    if len(candidates) == 1:
        return candidates[0].entity_id, "resolved"
    return "", "ambiguous"


def impact_targets(
    snapshot: CodeGraphSnapshot,
    root: Path,
    path: Path,
    symbol: str,
) -> tuple[tuple[ProjectSemanticEntity, ...], str]:
    if not path.exists():
        return (), f"impact target path does not exist: {path}"
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        return (), "impact target must be inside the workspace"
    if relative == ".":
        relative = ""
    if path.is_dir():
        candidates = tuple(
            entity for entity in snapshot.entities
            if (
                entity.entity_type in {
                    SemanticEntityType.MODULE,
                    SemanticEntityType.SYMBOL,
                    SemanticEntityType.TEST,
                }
                and (
                    not relative
                    or entity.source == relative
                    or entity.source.startswith(relative + "/")
                )
            )
        )
    else:
        candidates = tuple(
            entity for entity in snapshot.entities
            if entity.source == relative
        )
    if symbol:
        normalized = symbol.casefold()
        candidates = tuple(
            entity for entity in candidates
            if (
                entity.entity_type in {
                    SemanticEntityType.SYMBOL,
                    SemanticEntityType.TEST,
                }
                and (
                    entity.name.casefold() == normalized
                    or str(entity.metadata.get(
                        "qualified_name") or "").casefold() == normalized
                )
            )
        )
    elif path.is_file():
        candidates = tuple(
            entity for entity in candidates
            if entity.entity_type is SemanticEntityType.MODULE
        )
    if not candidates:
        suffix = f" for symbol {symbol!r}" if symbol else ""
        return (), f"no code graph target found{suffix}"
    if symbol and len(candidates) > 1:
        locations = ", ".join(
            entity_location(entity) for entity in candidates[:8])
        return (), f"ambiguous symbol {symbol!r}: {locations}"
    return candidates, ""


def entity_location(entity: ProjectSemanticEntity) -> str:
    path = str(entity.metadata.get("path") or entity.source or "")
    line = _metadata_int(entity.metadata.get("line"))
    return f"{path}:{line}" if path and line else path


def _metadata_int(value: object) -> int:
    try:
        return max(0, int(str(value or "0")))
    except (TypeError, ValueError):
        return 0


__all__ = [
    "CodeGraphFile",
    "CodeGraphIndex",
    "CodeGraphSnapshot",
    "ImpactPathStep",
    "ImpactRecord",
    "code_entity_id",
    "entity_location",
    "impact_targets",
    "impacted_entities",
    "parse_code_file",
]
