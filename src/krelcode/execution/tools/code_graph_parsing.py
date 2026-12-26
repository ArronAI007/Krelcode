"""Per-file AST/tree-sitter extraction for the incremental code graph."""

from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Sequence

from krelcode.contracts.state_objects import SemanticEntityType, SemanticRelationType, StateScope
from krelcode.contracts.state_semantics import ProjectSemanticEntity, ProjectSemanticRelation
from .repo_index import IndexFingerprint
from .symbols import SOURCE_EXTENSIONS

PY_EXTENSIONS = frozenset({".py", ".pyi"})
JS_EXTENSIONS = frozenset({
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
})
JS_IMPORT_RE = re.compile(
    r"""(?m)^\s*(?:import|export)\b[^;\n]*?\bfrom\s*['"]([^'"]+)['"]"""
    r"""|^\s*import\s*['"]([^'"]+)['"]"""
    r"""|\brequire\s*\(\s*['"]([^'"]+)['"]\s*\)""",
)
JS_SYMBOL_RE = re.compile(
    r"\b(?:class|function|interface|type|enum|namespace)\s+([A-Za-z_$][\w$]*)"
    r"|\bconst\s+([A-Za-z_$][\w$]*)\s*=",
)
PYTHON_EXTRACTOR_VERSION = "python-ast-v1"
JAVASCRIPT_REGEX_EXTRACTOR_VERSION = "javascript-regex-v1"


@dataclass(frozen=True)
class CodeGraphImport:
    target: str
    line: int
    internal: bool = False


@dataclass(frozen=True)
class CodeGraphReference:
    source_id: str
    name: str
    line: int


@dataclass(frozen=True)
class CodeGraphIssue:
    code: str
    path: str
    detail: str = ""


@dataclass(frozen=True)
class CodeGraphFile:
    relative_path: str
    fingerprint: IndexFingerprint
    digest: str
    module: ProjectSemanticEntity
    entities: tuple[ProjectSemanticEntity, ...]
    relations: tuple[ProjectSemanticRelation, ...]
    imports: tuple[CodeGraphImport, ...]
    references: tuple[CodeGraphReference, ...]
    extractor_version: str = ""
    issues: tuple[CodeGraphIssue, ...] = ()


def parse_code_file(
    *,
    relative_path: str,
    source: str,
    workspace_root: Path,
    fingerprint: IndexFingerprint,
) -> CodeGraphFile:
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    module = ProjectSemanticEntity(
        entity_id=code_entity_id("module", relative_path),
        entity_type=SemanticEntityType.MODULE,
        name=relative_path,
        scope=StateScope.PROJECT,
        project_id=str(workspace_root),
        source=relative_path,
        digest=digest,
        metadata={
            "path": relative_path,
            "line": 1,
            "character": 1,
            "module_name": python_module_name(relative_path)
            if Path(relative_path).suffix.lower() in PY_EXTENSIONS
            else without_source_suffix(relative_path),
        },
    )
    parsed = (
        _python_graph(relative_path, source, workspace_root, digest, module)
        if Path(relative_path).suffix.lower() in PY_EXTENSIONS
        else _javascript_graph(relative_path, source, workspace_root, digest, module)
    )
    return CodeGraphFile(
        relative_path=relative_path,
        fingerprint=fingerprint,
        digest=digest,
        module=module,
        entities=parsed[0],
        relations=parsed[1],
        imports=parsed[2],
        references=parsed[3],
        extractor_version=parsed[4],
        issues=(
            (CodeGraphIssue(
                code="parse-error",
                path=relative_path,
                detail=parsed[5],
            ),)
            if parsed[5] else ()
        ),
    )


def _python_graph(
    relative_path: str,
    source: str,
    workspace_root: Path,
    digest: str,
    module: ProjectSemanticEntity,
) -> tuple[
    tuple[ProjectSemanticEntity, ...],
    tuple[ProjectSemanticRelation, ...],
    tuple[CodeGraphImport, ...],
    tuple[CodeGraphReference, ...],
    str,
    str,
]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return (), (), (), (), PYTHON_EXTRACTOR_VERSION, "syntax-error"
    entities: list[ProjectSemanticEntity] = []
    relations: dict[str, ProjectSemanticRelation] = {}
    imports: dict[str, CodeGraphImport] = {}
    references: list[CodeGraphReference] = []
    current_module = str(module.metadata.get("module_name") or "")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.setdefault(alias.name, CodeGraphImport(
                    target=alias.name,
                    line=max(1, int(getattr(node, "lineno", 1))),
                    internal=False,
                ))
        elif isinstance(node, ast.ImportFrom):
            base = python_import_module(
                current_module, node.module or "", node.level)
            if base:
                imports.setdefault(base, CodeGraphImport(
                    target=base,
                    line=max(1, int(getattr(node, "lineno", 1))),
                    internal=bool(node.level),
                ))

    def visit(
        body: Sequence[ast.stmt],
        *,
        parent_id: str,
        qualified_prefix: str,
    ) -> None:
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                is_test = (
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name.startswith("test_")
                )
                qualified = ".".join(item for item in (
                    qualified_prefix, node.name) if item)
                entity = ProjectSemanticEntity(
                    entity_id=code_entity_id(
                        "symbol", relative_path, qualified),
                    entity_type=(
                        SemanticEntityType.TEST
                        if is_test else SemanticEntityType.SYMBOL
                    ),
                    name=node.name,
                    scope=StateScope.PROJECT,
                    project_id=str(workspace_root),
                    source=relative_path,
                    digest=digest,
                    metadata={
                        "path": relative_path,
                        "qualified_name": qualified,
                        "line": node.lineno,
                        "character": node.col_offset + 1,
                        "kind": _python_node_kind(node),
                        "is_test": is_test,
                    },
                )
                entities.append(entity)
                add_graph_relation(
                    relations,
                    parent_id,
                    entity.entity_id,
                    SemanticRelationType.CONTAINS,
                    source_path=relative_path,
                    line=node.lineno,
                    digest=digest,
                    backend="python-ast",
                )
                for child in ast.walk(node):
                    if (
                        isinstance(child, ast.Name)
                        and isinstance(child.ctx, ast.Load)
                    ):
                        references.append(CodeGraphReference(
                            source_id=entity.entity_id,
                            name=child.id,
                            line=max(1, int(getattr(child, "lineno", node.lineno))),
                        ))
                if isinstance(node, ast.ClassDef):
                    visit(
                        node.body,
                        parent_id=entity.entity_id,
                        qualified_prefix=qualified,
                    )

    visit(tuple(tree.body), parent_id=module.entity_id, qualified_prefix="")
    return (
        tuple(entities),
        tuple(relations.values()),
        tuple(sorted(imports.values(), key=lambda item: (item.line, item.target))),
        tuple(references),
        PYTHON_EXTRACTOR_VERSION,
        "",
    )


def _javascript_graph(
    relative_path: str,
    source: str,
    workspace_root: Path,
    digest: str,
    module: ProjectSemanticEntity,
) -> tuple[
    tuple[ProjectSemanticEntity, ...],
    tuple[ProjectSemanticRelation, ...],
    tuple[CodeGraphImport, ...],
    tuple[CodeGraphReference, ...],
    str,
    str,
]:
    from .symbols import parse_symbols

    entities: list[ProjectSemanticEntity] = []
    relations: dict[str, ProjectSemanticRelation] = {}
    parsed = parse_symbols(Path(relative_path), source)
    for _indent, line, text in parsed.symbols:
        match = JS_SYMBOL_RE.search(text)
        if match is None:
            continue
        name = next(value for value in match.groups() if value)
        is_test = (
            "test" in PurePosixPath(relative_path).parts
            or ".test." in relative_path
            or ".spec." in relative_path
        )
        entity = ProjectSemanticEntity(
            entity_id=code_entity_id("symbol", relative_path, name),
            entity_type=(
                SemanticEntityType.TEST
                if is_test else SemanticEntityType.SYMBOL
            ),
            name=name,
            scope=StateScope.PROJECT,
            project_id=str(workspace_root),
            source=relative_path,
            digest=digest,
            metadata={
                "path": relative_path,
                "qualified_name": name,
                "line": line,
                "character": max(1, text.find(name) + 1),
                "kind": "symbol",
                "is_test": is_test,
            },
        )
        entities.append(entity)
        add_graph_relation(
            relations,
            module.entity_id,
            entity.entity_id,
            SemanticRelationType.CONTAINS,
            source_path=relative_path,
            line=line,
            digest=digest,
            backend="javascript-parser",
        )
    imports = tuple(
        CodeGraphImport(
            target=_resolve_javascript_import(relative_path, next(
                value for value in match.groups() if value)),
            line=source.count("\n", 0, match.start()) + 1,
            internal=next(
                value for value in match.groups() if value
            ).startswith("."),
        )
        for match in JS_IMPORT_RE.finditer(source)
    )
    identifiers = set(re.findall(r"\b[A-Za-z_$][\w$]*\b", source))
    references = tuple(
        CodeGraphReference(
            source_id=entity.entity_id,
            name=identifier,
            line=max(1, source[:source.find(identifier)].count("\n") + 1),
        )
        for entity in entities
        for identifier in identifiers
        if identifier != entity.name
    )
    return (
        tuple(entities),
        tuple(relations.values()),
        imports,
        references,
        (
            parsed.backend
            if parsed.backend.startswith("tree-sitter-")
            else JAVASCRIPT_REGEX_EXTRACTOR_VERSION
        ),
        "",
    )


def code_entity_id(kind: str, *parts: str) -> str:
    stable = "\0".join((kind, *parts))
    return f"code:{kind}:{hashlib.sha256(stable.encode()).hexdigest()[:20]}"


def add_graph_relation(
    target: dict[str, ProjectSemanticRelation],
    source_id: str,
    target_id: str,
    relation_type: SemanticRelationType,
    *,
    confidence: float = 1.0,
    source_path: str = "",
    line: int = 0,
    digest: str = "",
    backend: str = "",
) -> None:
    relation_id = code_entity_id(
        "relation", source_id, relation_type.value, target_id)
    target.setdefault(relation_id, ProjectSemanticRelation(
        relation_id=relation_id,
        relation_type=relation_type,
        source_entity_id=source_id,
        target_entity_id=target_id,
        confidence=confidence,
        source=source_path or "code_graph",
        digest=digest,
        metadata={
            "path": source_path,
            "line": max(0, int(line)),
            "backend": backend or "code_graph",
        },
    ))


def python_module_name(relative_path: str) -> str:
    value = without_source_suffix(relative_path)
    if value.endswith("/__init__"):
        value = value[:-9]
    return value.replace("/", ".")


def python_import_module(
    current_module: str,
    imported: str,
    level: int,
) -> str:
    if level <= 0:
        return imported
    package = current_module.split(".")[:-1]
    remove = max(0, level - 1)
    if remove:
        package = package[:-remove]
    return ".".join([
        *package,
        *(imported.split(".") if imported else []),
    ])


def without_source_suffix(relative_path: str) -> str:
    path = Path(relative_path)
    if path.suffix.lower() in SOURCE_EXTENSIONS:
        return path.with_suffix("").as_posix()
    return path.as_posix()


def dependency_name(imported: str) -> str:
    value = imported.strip()
    if not value or value.startswith("."):
        return ""
    if value.startswith("@"):
        return "/".join(value.split("/")[:2])
    return value.split("/", 1)[0].split(".", 1)[0]


def _resolve_javascript_import(relative_path: str, imported: str) -> str:
    if not imported.startswith("."):
        return imported
    base = PurePosixPath(relative_path).parent
    resolved: list[str] = []
    for part in (base / imported).parts:
        if part in ("", "."):
            continue
        if part == "..":
            if resolved:
                resolved.pop()
            continue
        resolved.append(part)
    value = "/".join(resolved)
    return without_source_suffix(value)


def _python_node_kind(
    node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
) -> str:
    if isinstance(node, ast.ClassDef):
        return "class"
    if isinstance(node, ast.AsyncFunctionDef):
        return "async-function"
    return "function"


__all__ = [
    "CodeGraphFile",
    "CodeGraphImport",
    "CodeGraphIssue",
    "CodeGraphReference",
    "JS_EXTENSIONS",
    "PY_EXTENSIONS",
    "PYTHON_EXTRACTOR_VERSION",
    "add_graph_relation",
    "code_entity_id",
    "dependency_name",
    "parse_code_file",
    "python_import_module",
    "python_module_name",
    "without_source_suffix",
]
