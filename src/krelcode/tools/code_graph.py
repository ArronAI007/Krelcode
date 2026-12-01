"""Incremental code graph extraction and impact traversal.

Python definitions/imports come from ``ast``. JavaScript and TypeScript symbols
use repository symbol parsing (tree-sitter when installed, regex fallback), with
bounded import scanning. LSP references are optional query-time enrichment and
are only requested for an explicit impact-analysis target.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol, Sequence, cast
from urllib.parse import unquote, urlparse

from ..contracts.json import JsonObject, ToolExecutionData, ensure_json_object
from ..contracts.state_objects import (
    ProjectSemanticEntity,
    ProjectSemanticRelation,
    SemanticEntityType,
    SemanticRelationType,
    StateScope,
)
from ..contracts.tool import ToolContext, ToolResult, ToolTier
from .paths import (
    PathOutsideWorkspaceError,
    read_text_file_with_snapshot,
    resolve_in_workspace,
    safe_file_in_workspace,
)
from .prompt import ToolPromptExample
from .repo_index import IndexFingerprint, iter_source_files
from .code_graph_parsing import (
    CodeGraphFile,
    add_graph_relation as _add_relation,
    code_entity_id as _entity_id,
    dependency_name as _dependency_name,
    parse_code_file,
    without_source_suffix as _without_source_suffix,
)


@dataclass(frozen=True)
class CodeGraphSnapshot:
    files: tuple[CodeGraphFile, ...]
    entities: tuple[ProjectSemanticEntity, ...]
    relations: tuple[ProjectSemanticRelation, ...]
    parsed_files: int
    reused_files: int
    removed_files: int
    graph_digest: str


@dataclass(frozen=True)
class ImpactRecord:
    entity: ProjectSemanticEntity
    depth: int
    relation_type: str
    via_entity_id: str


class LSPManagerPort(Protocol):
    enabled: bool

    def server_for_path(self, path: str | Path) -> object | None: ...

    async def request_for_file(
        self,
        path: str | Path,
        method: str,
        params: Mapping[str, object],
        *,
        environment_id: str = "",
        workspace_root: str | Path | None = None,
    ) -> tuple[object, object, str, object]: ...


class CodeImpactTool:
    name = "code_impact"
    tool_tier = ToolTier.DISCOVERABLE
    read_only = True
    description = (
        "Analyze change impact through an incremental AST/tree-sitter code graph; "
        "optionally enrich the target with LSP references."
    )
    prompt = """\
Use code_impact only for explicit change-impact, dependency, caller, ownership or
test-coverage questions. Supply a workspace path and optional symbol. The tool
combines deterministic AST/tree-sitter relations; LSP references are queried
only for this impact-analysis request. Treat graph edges as discovery evidence,
then read affected code and tests before editing.
"""
    when_to_use = (
        "The user asks what a file or symbol change may affect.",
        "Incoming dependencies, callers, or likely verification tests are needed.",
    )
    when_not_to_use = (
        "The user only needs an ordinary lookup or the impact target is unknown.",
        "The relevant file and tests are already known and can be read directly.",
    )
    parameters: JsonObject = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Workspace-relative changed file or directory.",
            },
            "symbol": {
                "type": "string",
                "description": "Optional symbol name within the selected path.",
            },
            "max_depth": {
                "type": "integer",
                "minimum": 1,
                "maximum": 5,
                "default": 3,
            },
        },
        "additionalProperties": False,
    }
    prompt_examples = (
        ToolPromptExample(
            title="Trace callers before changing a shared symbol",
            input={
                "path": "src/service.py",
                "symbol": "handle_request",
                "max_depth": 2,
            },
            description=(
                "Find importing modules and likely verification tests before "
                "changing the selected implementation."
            ),
        ),
    )
    prompt_version = "1"

    def __init__(self, lsp_manager: object | None = None) -> None:
        self.index = CodeGraphIndex()
        self.lsp_manager = lsp_manager

    async def execute(
        self,
        args: JsonObject,
        ctx: ToolContext,
    ) -> ToolResult:
        try:
            raw_path = str(args.get("path") or ".").strip()
            path = resolve_in_workspace(ctx, raw_path)
        except (PathOutsideWorkspaceError, ValueError) as exc:
            return ToolResult(content=str(exc), is_error=True)
        root = ctx.workspace_root.resolve()
        snapshot = await asyncio.to_thread(self.index.build, root)
        targets, error = _impact_targets(snapshot, root, path, str(
            args.get("symbol") or "").strip())
        if error:
            return ToolResult(content=error, is_error=True)
        max_depth = max(1, min(
            5,
            int(str(args.get("max_depth") or 3)),
        ))
        impacted = impacted_entities(
            snapshot, tuple(item.entity_id for item in targets),
            max_depth=max_depth)
        lsp_records = await self._lsp_impact(
            snapshot, targets, ctx, max_depth=max_depth)
        merged = [
            record for record in impacted
        ] + [
            record for record in lsp_records
            if all(
                prior.entity.entity_id != record.entity.entity_id
                for prior in impacted
            )
        ]
        lines = [
            "Code impact graph",
            f"targets: {', '.join(item.name for item in targets)}",
            f"files: parsed={snapshot.parsed_files} "
            f"reused={snapshot.reused_files} removed={snapshot.removed_files}",
            f"affected: {len(merged)}",
        ]
        for record in merged:
            entity = record.entity
            location = _entity_location(entity)
            lines.append(
                f"- {SemanticEntityType(entity.entity_type).value} {entity.name}"
                f"{(' ' + location) if location else ''}"
                f" · depth {record.depth} · {record.relation_type}")
        if not merged:
            lines.append("- no deterministic incoming impact edges found")
        data = {
            "targets": [
                item.to_dict() for item in targets
            ],
            "impacted": [
                {
                    "entity": record.entity.to_dict(),
                    "depth": record.depth,
                    "relation_type": record.relation_type,
                    "via_entity_id": record.via_entity_id,
                }
                for record in merged
            ],
            "incremental": {
                "parsed_files": snapshot.parsed_files,
                "reused_files": snapshot.reused_files,
                "removed_files": snapshot.removed_files,
            },
            "graph_digest": snapshot.graph_digest,
            "lsp_enriched": bool(lsp_records),
        }
        return ToolResult(
            content="\n".join(lines),
            data=cast(ToolExecutionData, ensure_json_object(
                data, path="code_impact.data")),
        )

    async def _lsp_impact(
        self,
        snapshot: CodeGraphSnapshot,
        targets: Sequence[ProjectSemanticEntity],
        ctx: ToolContext,
        *,
        max_depth: int,
    ) -> tuple[ImpactRecord, ...]:
        manager = cast(LSPManagerPort | None, self.lsp_manager)
        if manager is None or not manager.enabled:
            return ()
        entity_by_id = {
            entity.entity_id: entity for entity in snapshot.entities
        }
        records: dict[str, ImpactRecord] = {}
        for target in targets:
            line = _metadata_int(target.metadata.get("line"))
            character = _metadata_int(target.metadata.get("character"))
            source = str(target.source or "")
            if not line or not source:
                continue
            path = (ctx.workspace_root / source).resolve()
            if manager.server_for_path(path) is None:
                continue
            try:
                result, _, _, _ = await manager.request_for_file(
                    path,
                    "textDocument/references",
                    {
                        "position": {
                            "line": max(0, line - 1),
                            "character": max(0, character - 1),
                        },
                        "context": {"includeDeclaration": False},
                    },
                    environment_id=ctx.environment_id,
                    workspace_root=ctx.workspace_root,
                )
            except Exception:
                continue
            for relative in _lsp_reference_paths(result, ctx.workspace_root):
                module_id = next((
                    entity.entity_id
                    for entity in snapshot.entities
                    if (
                        entity.entity_type is SemanticEntityType.MODULE
                        and entity.source == relative
                    )
                ), "")
                entity = entity_by_id.get(module_id)
                if entity is None:
                    continue
                records.setdefault(entity.entity_id, ImpactRecord(
                    entity=entity,
                    depth=min(1, max_depth),
                    relation_type="lsp_reference",
                    via_entity_id=target.entity_id,
                ))
        return tuple(records.values())


class CodeGraphIndex:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._files: dict[str, CodeGraphFile] = {}

    def clear(self) -> None:
        with self._lock:
            self._files.clear()

    def build(self, workspace_root: Path) -> CodeGraphSnapshot:
        root = workspace_root.resolve()
        parsed = 0
        reused = 0
        seen: set[str] = set()
        with self._lock:
            for path in iter_source_files(root, root):
                try:
                    resolved = path.resolve(strict=True)
                    before = IndexFingerprint.from_stat(resolved.stat())
                    relative = resolved.relative_to(root).as_posix()
                except (OSError, RuntimeError, ValueError):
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
                    continue
                if before != after or not safe_file_in_workspace(resolved, root):
                    continue
                parsed_file = parse_code_file(
                    relative_path=relative,
                    source=source,
                    workspace_root=root,
                    fingerprint=after,
                )
                self._files[relative] = parsed_file
                seen.add(relative)
                parsed += 1
            removed = tuple(
                relative for relative in self._files
                if relative not in seen
            )
            for relative in removed:
                self._files.pop(relative, None)
            snapshot = self._link_files(root)
            return CodeGraphSnapshot(
                files=snapshot.files,
                entities=snapshot.entities,
                relations=snapshot.relations,
                parsed_files=parsed,
                reused_files=reused,
                removed_files=len(removed),
                graph_digest=snapshot.graph_digest,
            )

    def _link_files(self, root: Path) -> CodeGraphSnapshot:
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
        for item in files:
            for imported in item.imports:
                target = _resolve_import(imported, module_index)
                if target:
                    _add_relation(
                        relations,
                        item.module.entity_id,
                        target,
                        SemanticRelationType.IMPORTS,
                    )
                    continue
                dependency_name = _dependency_name(imported)
                if not dependency_name:
                    continue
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
                )
        entities.update(dependency_entities)

        for item in files:
            for source_id, name in item.references:
                target = _resolve_symbol(name, source_id, symbol_index, entities)
                if target and target != source_id:
                    _add_relation(
                        relations,
                        source_id,
                        target,
                        SemanticRelationType.REFERENCES,
                        confidence=0.8,
                    )
            for entity in item.entities:
                if entity.entity_type is not SemanticEntityType.TEST:
                    continue
                target_name = entity.name[5:] if entity.name.startswith("test_") else ""
                target = _resolve_symbol(
                    target_name, entity.entity_id, symbol_index, entities)
                if target and target != entity.entity_id:
                    _add_relation(
                        relations,
                        entity.entity_id,
                        target,
                        SemanticRelationType.VERIFIES,
                        confidence=0.6,
                    )

        ordered_entities = tuple(sorted(
            entities.values(), key=lambda item: item.entity_id))
        ordered_relations = tuple(sorted(
            relations.values(), key=lambda item: item.relation_id))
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
            output.append(ImpactRecord(
                entity=source,
                depth=depth + 1,
                relation_type=SemanticRelationType(
                    relation.relation_type).value,
                via_entity_id=target_id,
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


def _resolve_symbol(
    name: str,
    source_id: str,
    index: Mapping[str, Sequence[ProjectSemanticEntity]],
    entities: Mapping[str, ProjectSemanticEntity],
) -> str:
    if not name:
        return ""
    candidates = tuple(index.get(name, ()))
    if not candidates:
        return ""
    source = entities.get(source_id)
    if source is not None:
        same_file = tuple(
            item for item in candidates if item.source == source.source)
        if len(same_file) == 1:
            return same_file[0].entity_id
    return candidates[0].entity_id if len(candidates) == 1 else ""


def _impact_targets(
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
            _entity_location(entity) for entity in candidates[:8])
        return (), f"ambiguous symbol {symbol!r}: {locations}"
    return candidates, ""


def _lsp_reference_paths(
    result: object,
    workspace_root: Path,
) -> tuple[str, ...]:
    if not isinstance(result, list):
        return ()
    root = workspace_root.resolve()
    paths: list[str] = []
    for item in result:
        if not isinstance(item, Mapping):
            continue
        uri = item.get("uri") or item.get("targetUri")
        if not isinstance(uri, str) or not uri:
            continue
        parsed = urlparse(uri)
        if parsed.scheme not in ("", "file"):
            continue
        raw_path = unquote(parsed.path) if parsed.scheme else uri
        try:
            relative = Path(raw_path).resolve().relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        paths.append(relative)
    return tuple(dict.fromkeys(paths))


def _entity_location(entity: ProjectSemanticEntity) -> str:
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
    "CodeImpactTool",
    "CodeGraphSnapshot",
    "ImpactRecord",
    "impacted_entities",
    "parse_code_file",
]
