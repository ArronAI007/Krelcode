"""Model-facing incremental code impact analysis tool."""
from __future__ import annotations

from ..core.layout import WorkspaceLayout

import asyncio
import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping, Protocol, Sequence, cast
from urllib.parse import unquote, urlparse

from ..contracts.json import JsonObject, ToolExecutionData, ensure_json_object
from ..contracts.ontology import OntologyRuleStatus
from ..contracts.derived_view import EvidenceAuthorityKind, ReadConsistencyMode
from krelcode.contracts.derived_view_derivation import evaluate_derived_read, evidence_freshness_envelope
from krelcode.contracts.state_objects import SemanticEntityType
from krelcode.contracts.state_semantics import ProjectSemanticEntity
from ..contracts.tool import ToolContext, ToolResult, ToolTier
from .code_graph import (
    CodeGraphIndex,
    CodeGraphSnapshot,
    ImpactPathStep,
    ImpactRecord,
    code_entity_id,
    entity_location,
    impacted_entities,
    impact_targets,
)
from .code_graph_policy import (
    CodeGraphVisibilityPolicy,
    filter_code_graph,
    load_code_graph_visibility_policy,
)
from .paths import PathOutsideWorkspaceError, resolve_in_workspace
from .prompt import ToolPromptExample
from .ontology_rules import (
    DEFAULT_ONTOLOGY_RULES,
    build_ontology_evidence,
    evaluate_ontology_rules,
)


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
only for this impact-analysis request. Treat graph edges and paths as discovery
evidence, then read affected code and tests before editing.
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
            "operation": {
                "type": "string",
                "enum": [
                    "analyze",
                    "status",
                    "rollback",
                    "schema-status",
                    "schema-migrate",
                    "schema-rollback",
                ],
                "default": "analyze",
            },
            "schema_version": {
                "type": "string",
                "description": "Target version for schema-migrate.",
            },
            "read_consistency": {
                "type": "string",
                "enum": [
                    "authoritative",
                    "snapshot",
                    "derived_ok",
                    "latest_available",
                ],
                "default": "derived_ok",
            },
            "required_generation": {
                "type": "integer",
                "minimum": 0,
            },
            "maximum_index_age_ms": {
                "type": "integer",
                "minimum": 0,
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

    def __init__(
        self,
        lsp_manager: object | None = None,
        visibility_policy: CodeGraphVisibilityPolicy | None = None,
        view_runtime: object | None = None,
    ) -> None:
        self.index = CodeGraphIndex()
        self.lsp_manager = lsp_manager
        self.visibility_policy = visibility_policy
        self.view_runtime = view_runtime

    async def execute(
        self,
        args: JsonObject,
        ctx: ToolContext,
    ) -> ToolResult:
        root = ctx.workspace_root.resolve()
        operation = str(args.get("operation") or "analyze").strip().lower()
        if operation == "schema-status":
            try:
                state = await asyncio.to_thread(
                    self.index.schema_state, root)
            except ValueError as exc:
                return ToolResult(content=str(exc), is_error=True)
            return _schema_result(state)
        if operation == "schema-migrate":
            target = str(args.get("schema_version") or "").strip()
            if not target:
                return ToolResult(
                    content="schema-migrate requires schema_version",
                    is_error=True,
                )
            try:
                state = await asyncio.to_thread(
                    self.index.migrate_schema, root, target)
            except ValueError as exc:
                return ToolResult(content=str(exc), is_error=True)
            return _schema_result(state, migrated=True)
        if operation == "schema-rollback":
            try:
                state = await asyncio.to_thread(
                    self.index.rollback_schema, root)
            except ValueError as exc:
                return ToolResult(content=str(exc), is_error=True)
            return _schema_result(state, rolled_back=True)
        if operation == "status":
            snapshot = await asyncio.to_thread(self.index.load, root)
            return _status_result(self.index, snapshot, root)
        if operation == "rollback":
            try:
                snapshot = await asyncio.to_thread(self.index.rollback, root)
            except ValueError as exc:
                return ToolResult(content=str(exc), is_error=True)
            return _status_result(
                self.index, snapshot, root, rolled_back=True)
        try:
            raw_path = str(args.get("path") or ".").strip()
            path = resolve_in_workspace(ctx, raw_path)
            consistency = ReadConsistencyMode(str(
                args.get("read_consistency") or "derived_ok"))
            required_generation = max(
                0, int(str(args.get("required_generation") or 0)))
            maximum_index_age_ms = max(
                0, int(str(args.get("maximum_index_age_ms") or 0)))
        except (PathOutsideWorkspaceError, ValueError) as exc:
            return ToolResult(content=str(exc), is_error=True)
        try:
            policy = self.visibility_policy or load_code_graph_visibility_policy(
                WorkspaceLayout.for_workspace(root).semantics_visibility)
        except ValueError as exc:
            return ToolResult(content=str(exc), is_error=True)
        principal = (
            str(ctx.principal.subject)
            if ctx.principal is not None else "local"
        )
        refresh = consistency in {
            ReadConsistencyMode.AUTHORITATIVE,
            ReadConsistencyMode.DERIVED_OK,
        }
        runtime_job = self._start_derived_job(root)
        raw_snapshot = await asyncio.to_thread(
            self.index.build if refresh else self.index.load,
            root,
        )
        read_decision = evaluate_derived_read(
            self.index.derived_view_watermark(root),
            mode=consistency,
            required_generation=required_generation,
            maximum_index_age_ms=maximum_index_age_ms,
        )
        register = getattr(self.view_runtime, "register_watermark", None)
        if callable(register):
            try:
                register(read_decision.watermark)
            except Exception:
                pass
        if not read_decision.allowed:
            self._record_read_decision(read_decision)
            self._finish_derived_job(
                runtime_job, failed=True,
                reason=read_decision.reason)
            return ToolResult(
                content=(
                    f"Code graph unavailable for {consistency.value}: "
                    f"{read_decision.reason}"
                ),
                is_error=True,
                data=ensure_json_object({
                    "read_decision": read_decision.to_dict(),
                }, path="code_impact.read_decision"),
            )
        self._record_read_decision(read_decision)
        self._finish_derived_job(runtime_job, failed=False)
        self._record_catalog_access(read_decision.watermark.view_id, ctx)
        snapshot = filter_code_graph(
            raw_snapshot, policy, principal=principal)
        targets, error = impact_targets(snapshot, root, path, str(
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
            snapshot,
            targets,
            ctx,
            max_depth=max_depth,
            policy=policy,
            principal=principal,
        )
        merged = [
            record for record in impacted
        ] + [
            record for record in lsp_records
            if all(
                prior.entity.entity_id != record.entity.entity_id
                for prior in impacted
            )
        ]
        rule_results = evaluate_ontology_rules(
            snapshot, targets, merged, rules=DEFAULT_ONTOLOGY_RULES)
        ontology_evidence = build_ontology_evidence(
            targets,
            merged,
            DEFAULT_ONTOLOGY_RULES,
            rule_results,
        )
        freshness = evidence_freshness_envelope(
            authority_kind=EvidenceAuthorityKind.DERIVED,
            source_version=str(snapshot.generation),
            source_digest=snapshot.graph_digest,
            decision=read_decision,
        ).to_dict()
        ontology_evidence = tuple(
            replace(
                item,
                metadata={
                    **dict(item.metadata),
                    "freshness_envelope": freshness,
                },
            )
            for item in ontology_evidence
        )
        lines = [
            "Code impact graph",
            f"targets: {', '.join(item.name for item in targets)}",
            f"generation: {snapshot.generation}"
            f" · previous: {snapshot.previous_generation}",
            f"files: parsed={snapshot.parsed_files} "
            f"reused={snapshot.reused_files} removed={snapshot.removed_files}",
            f"visible entities: {len(snapshot.entities)}"
            f" · relations: {len(snapshot.relations)}",
            f"affected: {len(merged)}",
        ]
        for record in merged:
            entity = record.entity
            location = entity_location(entity)
            lines.append(
                f"- {SemanticEntityType(entity.entity_type).value} {entity.name}"
                f"{(' ' + location) if location else ''}"
                f" · depth {record.depth} · {record.relation_type}")
        for result in rule_results:
            lines.append(
                f"- rule {result.rule_id}: "
                f"{OntologyRuleStatus(result.status).value}"
                f" · {result.statement}")
        if not merged:
            lines.append("- no visible incoming impact paths found")
        data = {
            "targets": [item.to_dict() for item in targets],
            "impacted": [
                {
                    "entity": record.entity.to_dict(),
                    "depth": record.depth,
                    "relation_type": record.relation_type,
                    "via_entity_id": record.via_entity_id,
                    "path": [step.to_dict() for step in record.path],
                }
                for record in merged
            ],
            "incremental": {
                "parsed_files": snapshot.parsed_files,
                "reused_files": snapshot.reused_files,
                "removed_files": snapshot.removed_files,
            },
            "graph_digest": snapshot.graph_digest,
            "generation": snapshot.generation,
            "previous_generation": snapshot.previous_generation,
            "ontology": self.index.schema_state(root),
            "read_decision": read_decision.to_dict(),
            "derived_view_metrics": self._derived_view_metrics(root),
            "extractor_versions": list(snapshot.extractor_versions),
            "coverage": snapshot.coverage.to_dict(),
            "parse_issues": [
                {
                    "code": item.code,
                    "path": item.path,
                    "detail": item.detail,
                }
                for item in snapshot.issues[:100]
            ],
            "ontology_rules": [item.to_dict() for item in rule_results],
            "evidence": [item.to_dict() for item in ontology_evidence],
            "lsp_enriched": bool(lsp_records),
            "visibility": {
                "filtered": True,
                "visible_entities": len(snapshot.entities),
                "visible_relations": len(snapshot.relations),
            },
        }
        return ToolResult(
            content="\n".join(lines),
            data=cast(ToolExecutionData, ensure_json_object(
                data, path="code_impact.data")),
        )

    def _start_derived_job(self, root: Path) -> str:
        enqueue = getattr(self.view_runtime, "enqueue", None)
        claim = getattr(self.view_runtime, "claim", None)
        if not callable(enqueue):
            return ""
        view_id = f"code-graph:{root.resolve()}"
        extractor_versions = [
            "python-ast-v1",
            "tree-sitter-or-regex-v1",
        ]
        source_watermark = f"pending:{root.stat().st_mtime_ns}"
        idempotency_seed = json.dumps(
            {
                "view_id": view_id,
                "source_watermark": source_watermark,
                "extractor_versions": extractor_versions,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        try:
            job = enqueue(
                view_id=view_id,
                kind="code_graph",
                source_watermark=source_watermark,
                idempotency_key=(
                    "code-graph:"
                    + hashlib.sha256(
                        idempotency_seed.encode("utf-8")
                    ).hexdigest()
                ),
                payload={"extractor_versions": extractor_versions},
            )
            if callable(claim):
                claimed = claim(limit=1, job_id=getattr(job, "job_id", ""))
                if claimed:
                    return str(getattr(claimed[0], "job_id", ""))
            return str(getattr(job, "job_id", ""))
        except Exception:
            return ""

    def _finish_derived_job(
        self,
        job_id: str,
        *,
        failed: bool,
        reason: str = "",
    ) -> None:
        if not job_id:
            return
        method = getattr(
            self.view_runtime,
            "fail" if failed else "complete",
            None,
        )
        if not callable(method):
            return
        try:
            if failed:
                method(job_id, reason or "code-graph-unavailable")
            else:
                method(job_id)
        except Exception:
            pass

    def _record_read_decision(self, decision: object) -> None:
        record = getattr(self.view_runtime, "record_read", None)
        if callable(record):
            try:
                record(decision)
            except Exception:
                pass

    def _record_catalog_access(
        self,
        view_id: str,
        ctx: ToolContext,
    ) -> None:
        catalog = getattr(self.view_runtime, "state_object_catalog", None)
        record_access = getattr(catalog, "record_access", None)
        if not callable(record_access):
            return
        grant = getattr(ctx.runtime, "capability_grant", None)
        metadata = getattr(grant, "metadata", {})
        try:
            record_access(
                view_id,
                principal_id=(
                    str(ctx.principal.subject)
                    if ctx.principal is not None else "local"
                ),
                workspace_id=str(ctx.runtime.workspace_id or ""),
                agent_id=str(
                    metadata.get("agent_id", "")
                    if isinstance(metadata, Mapping) else ""
                ),
                task_id=str(getattr(grant, "task_id", "") or ""),
                execution_id=str(ctx.runtime.turn_id or ""),
            )
        except KeyError:
            pass

    def _derived_view_metrics(self, root: Path) -> dict[str, object]:
        metrics = getattr(self.view_runtime, "metrics", None)
        if callable(metrics):
            try:
                value = metrics(view_id=f"code-graph:{root.resolve()}")
                to_dict = getattr(value, "to_dict", None)
                if callable(to_dict):
                    return dict(to_dict())
            except Exception:
                return {}
        return {}

    async def _lsp_impact(
        self,
        snapshot: CodeGraphSnapshot,
        targets: Sequence[ProjectSemanticEntity],
        ctx: ToolContext,
        *,
        max_depth: int,
        policy: CodeGraphVisibilityPolicy,
        principal: str,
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
            for relative, reference_line in _lsp_reference_paths(
                result, ctx.workspace_root
            ):
                if not policy.allows(relative, principal):
                    continue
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
                step = ImpactPathStep(
                    relation_id=code_entity_id(
                        "relation",
                        entity.entity_id,
                        "lsp_reference",
                        target.entity_id,
                        relative,
                        str(reference_line),
                    ),
                    relation_type="lsp_reference",
                    source_entity_id=entity.entity_id,
                    target_entity_id=target.entity_id,
                    evidence_source=relative,
                    evidence_line=reference_line,
                    evidence_digest=entity.digest,
                    confidence=1.0,
                )
                records.setdefault(entity.entity_id, ImpactRecord(
                    entity=entity,
                    depth=min(1, max_depth),
                    relation_type="lsp_reference",
                    via_entity_id=target.entity_id,
                    path=(step,),
                ))
        return tuple(records.values())


def _status_result(
    index: CodeGraphIndex,
    snapshot: CodeGraphSnapshot,
    root: Path,
    *,
    rolled_back: bool = False,
) -> ToolResult:
    state = index.state()
    schema = index.schema_state(root)
    content = (
        f"Code graph generation {snapshot.generation}"
        f" · previous {snapshot.previous_generation}"
        f" · status {state['status']}"
        f" · ontology {schema['current_version']}"
    )
    return ToolResult(
        content=content,
        data=cast(ToolExecutionData, ensure_json_object({
            "generation": snapshot.generation,
            "previous_generation": snapshot.previous_generation,
            "graph_digest": snapshot.graph_digest,
            "status": state["status"],
            "state_path": state["state_path"],
            "rolled_back": rolled_back,
            "ontology": schema,
        }, path="code_impact.status")),
    )


def _schema_result(
    state: Mapping[str, object],
    *,
    migrated: bool = False,
    rolled_back: bool = False,
) -> ToolResult:
    content = (
        f"Ontology schema {state.get('current_version', '-')}"
        f" · previous {state.get('previous_version', '-')}"
        f" · status {state.get('status', '-')}"
    )
    data = dict(state)
    data["migrated"] = migrated
    data["rolled_back"] = rolled_back
    return ToolResult(
        content=content,
        data=cast(ToolExecutionData, ensure_json_object(
            data, path="code_impact.schema")),
    )


def _lsp_reference_paths(
    result: object,
    workspace_root: Path,
) -> tuple[tuple[str, int], ...]:
    if not isinstance(result, list):
        return ()
    root = workspace_root.resolve()
    paths: list[tuple[str, int]] = []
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
        line = 0
        range_value = item.get("range")
        if isinstance(range_value, Mapping):
            start = range_value.get("start")
            if isinstance(start, Mapping):
                line = _metadata_int(start.get("line")) + 1
        paths.append((relative, line))
    return tuple(dict.fromkeys(paths))


def _metadata_int(value: object) -> int:
    try:
        return max(0, int(str(value or "0")))
    except (TypeError, ValueError):
        return 0


__all__ = ["CodeImpactTool", "LSPManagerPort"]
