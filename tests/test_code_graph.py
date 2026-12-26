"""Incremental code graph and impact-analysis tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Mapping, cast

from krelcode.contracts.json import JsonObject
from krelcode.contracts.state_objects import SemanticEntityType, SemanticRelationType
from krelcode.contracts.state_semantics import ProjectSemanticRelation
from krelcode.contracts.tool import ToolContext
from krelcode.execution.tools.code_graph import CodeGraphIndex, impacted_entities
from krelcode.execution.tools.code_impact_tool import CodeImpactTool
from krelcode.execution.tools.code_graph_policy import CodeGraphPathRule, CodeGraphVisibilityPolicy, filter_code_graph
from krelcode.execution.tools.ontology_schema import OntologySchemaError


def _write_fixture(root: Path) -> None:
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "util.py").write_text(
        "def helper():\n"
        "    return 1\n",
        encoding="utf-8",
    )
    (root / "src" / "service.py").write_text(
        "from .util import helper\n\n"
        "def run():\n"
        "    return helper()\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_service.py").write_text(
        "from src.service import run\n\n"
        "def test_run():\n"
        "    assert run() == 1\n",
        encoding="utf-8",
    )


def test_code_graph_is_incremental_and_links_imports_references_and_tests(
    tmp_path: Path,
) -> None:
    _write_fixture(tmp_path)
    index = CodeGraphIndex()

    first = index.build(tmp_path)
    assert first.parsed_files == 4
    assert first.reused_files == 0
    assert any(
        SemanticRelationType(relation.relation_type).value == "imports"
        for relation in first.relations
    )
    assert any(
        SemanticRelationType(relation.relation_type).value == "references"
        for relation in first.relations
    )
    assert any(
        SemanticRelationType(relation.relation_type).value == "verifies"
        for relation in first.relations
    )

    second = index.build(tmp_path)
    assert second.parsed_files == 0
    assert second.reused_files == 4
    assert second.graph_digest == first.graph_digest
    assert first.coverage.files_seen == 4
    assert first.coverage.files_indexed == 4
    assert first.coverage.imports_total == 2
    assert first.coverage.imports_resolved == 2
    assert first.coverage.imports_unresolved == 0
    assert first.coverage.tests_total == 1
    assert first.coverage.tests_linked == 1
    assert first.coverage.to_dict()["edge_evidence_rate"] == 1.0

    (tmp_path / "src" / "service.py").write_text(
        "from .util import helper\n\n"
        "def run():\n"
        "    value = helper()\n"
        "    return value\n",
        encoding="utf-8",
    )
    third = index.build(tmp_path)
    assert third.parsed_files == 1
    assert third.reused_files == 3


def test_code_graph_reports_parse_failures_and_unresolved_imports(
    tmp_path: Path,
) -> None:
    (tmp_path / "bad.py").write_text(
        "def broken(:\n",
        encoding="utf-8",
    )
    (tmp_path / "consumer.py").write_text(
        "from .missing import missing\n",
        encoding="utf-8",
    )

    snapshot = CodeGraphIndex().build(tmp_path)

    assert snapshot.coverage.files_seen == 2
    assert snapshot.coverage.parse_failures == 1
    assert snapshot.coverage.imports_unresolved == 1
    assert any(
        issue.code == "parse-error" and issue.path == "bad.py"
        for issue in snapshot.issues
    )


def test_impact_analysis_reaches_importers_from_syntax_only(tmp_path: Path) -> None:
    _write_fixture(tmp_path)
    snapshot = CodeGraphIndex().build(tmp_path)
    target = next(
        entity for entity in snapshot.entities
        if SemanticEntityType(entity.entity_type).value == "module"
        and entity.source == "src/util.py"
    )

    impact = impacted_entities(
        snapshot,
        (target.entity_id,),
        max_depth=3,
    )
    paths = {
        record.entity.source for record in impact
        if record.entity.source
    }

    assert "src/service.py" in paths
    assert "tests/test_service.py" in paths
    service = next(
        record for record in impact
        if record.entity.source == "src/service.py")
    assert service.path
    assert all(step.evidence_source for step in service.path)
    assert all(step.evidence_digest for step in service.path)


def test_javascript_import_and_symbol_edges_use_available_parser(
    tmp_path: Path,
) -> None:
    web = tmp_path / "web"
    web.mkdir()
    (web / "util.ts").write_text(
        "export function helper() { return 1; }\n",
        encoding="utf-8",
    )
    (web / "app.ts").write_text(
        'import { helper } from "./util";\n'
        "export function run() { return helper(); }\n",
        encoding="utf-8",
    )

    snapshot = CodeGraphIndex().build(tmp_path)

    assert any(
        SemanticRelationType(relation.relation_type).value == "imports"
        and any(
            entity.entity_id == relation.target_entity_id
            and entity.source == "web/util.ts"
            for entity in snapshot.entities
        )
        for relation in snapshot.relations
    )


class _FakeLSP:
    enabled = True

    def __init__(self, location: Path) -> None:
        self.location = location

    def server_for_path(self, path: str | Path) -> object | None:
        return object()

    async def request_for_file(
        self,
        path: str | Path,
        method: str,
        params: Mapping[str, object],
        *,
        environment_id: str = "",
        workspace_root: str | Path | None = None,
    ) -> tuple[object, object, str, object]:
        return [{"uri": self.location.as_uri()}], object(), "", object()


def test_code_impact_tool_uses_lsp_only_for_explicit_target(
    tmp_path: Path,
) -> None:
    _write_fixture(tmp_path)
    consumer = tmp_path / "src" / "lsp_consumer.py"
    consumer.write_text("def external_consumer():\n    pass\n", encoding="utf-8")
    tool = CodeImpactTool(_FakeLSP(consumer))

    result = asyncio.run(tool.execute(
        {
            "path": "src/util.py",
            "symbol": "helper",
            "max_depth": 2,
        },
        ToolContext(workspace_root=tmp_path),
    ))

    assert result.is_error is False
    assert result.data["lsp_enriched"] is True
    impacted = result.data["impacted"]
    assert isinstance(impacted, list)
    assert any(
        cast(JsonObject, item)["relation_type"] == "lsp_reference"
        and cast(
            JsonObject,
            cast(JsonObject, item)["entity"],
        )["source"] == "src/lsp_consumer.py"
        for item in impacted
        if isinstance(item, dict)
    )
    lsp_record = next(
        item for item in impacted
        if isinstance(item, dict)
        and item.get("relation_type") == "lsp_reference"
    )
    path = lsp_record["path"]
    assert isinstance(path, list)
    first_step = cast(JsonObject, path[0])
    assert first_step["evidence_source"] == "src/lsp_consumer.py"
    rules = result.data["ontology_rules"]
    evidence = result.data["evidence"]
    assert isinstance(rules, list) and rules
    assert isinstance(evidence, list) and evidence
    assert any(
        isinstance(item, dict)
        and item.get("kind") == "relation-path"
        for item in evidence
    )
    assert any(
        isinstance(item, dict)
        and item.get("kind") == "rule-result"
        for item in evidence
    )


def test_visibility_filters_nodes_and_edges_before_traversal(
    tmp_path: Path,
) -> None:
    _write_fixture(tmp_path)
    secret = tmp_path / "src" / "secret.py"
    secret.write_text(
        "from .util import helper\n\n"
        "def secret_consumer():\n"
        "    return helper()\n",
        encoding="utf-8",
    )
    snapshot = CodeGraphIndex().build(tmp_path)
    policy = CodeGraphVisibilityPolicy(
        rules=(CodeGraphPathRule("src/secret.py", allow=False),),
    )

    filtered = filter_code_graph(snapshot, policy, principal="local")
    target = next(
        entity for entity in filtered.entities
        if entity.source == "src/util.py"
        and SemanticEntityType(entity.entity_type).value == "module"
    )
    records = impacted_entities(
        filtered, (target.entity_id,), max_depth=3)

    assert all(
        entity.source != "src/secret.py"
        for entity in filtered.entities
    )
    assert all(
        record.entity.source != "src/secret.py"
        for record in records
    )


def test_principal_restricted_path_is_hidden_from_other_principals(
    tmp_path: Path,
) -> None:
    _write_fixture(tmp_path)
    private = tmp_path / "private"
    private.mkdir()
    caller = private / "caller.py"
    caller.write_text(
        "from src.util import helper\n\n"
        "def private_consumer():\n"
        "    return helper()\n",
        encoding="utf-8",
    )
    snapshot = CodeGraphIndex().build(tmp_path)
    policy = CodeGraphVisibilityPolicy(
        rules=(CodeGraphPathRule(
            "private/**", allow=True, principals=("alice",)),),
    )

    assert any(
        entity.source == "private/caller.py"
        for entity in filter_code_graph(
            snapshot, policy, principal="alice").entities
    )
    assert not any(
        entity.source == "private/caller.py"
        for entity in filter_code_graph(
            snapshot, policy, principal="bob").entities
    )


def test_edge_evidence_path_can_be_filtered_independently(
    tmp_path: Path,
) -> None:
    _write_fixture(tmp_path)
    snapshot = CodeGraphIndex().build(tmp_path)
    visible = tuple(
        entity for entity in snapshot.entities
        if entity.entity_type is not SemanticEntityType.DEPENDENCY
    )[:2]
    edge = ProjectSemanticRelation(
        relation_id="edge:private",
        relation_type=SemanticRelationType.REFERENCES,
        source_entity_id=visible[0].entity_id,
        target_entity_id=visible[1].entity_id,
        source="private/edge.py",
        metadata={"path": "private/edge.py", "line": 7},
    )
    snapshot = replace(
        snapshot,
        relations=snapshot.relations + (edge,),
    )
    policy = CodeGraphVisibilityPolicy(
        rules=(CodeGraphPathRule("private/**", allow=False),),
    )

    filtered = filter_code_graph(snapshot, policy, principal="local")

    assert any(
        entity.entity_id == visible[0].entity_id
        for entity in filtered.entities
    )
    assert all(
        relation.relation_id != "edge:private"
        for relation in filtered.relations
    )


def test_code_graph_rolls_back_to_previous_generation(
    tmp_path: Path,
) -> None:
    _write_fixture(tmp_path)
    index = CodeGraphIndex()
    first = index.build(tmp_path)
    assert first.generation == 1

    (tmp_path / "src" / "service.py").write_text(
        "from .util import helper\n\n"
        "def run():\n"
        "    value = helper()\n"
        "    return value\n",
        encoding="utf-8",
    )
    second = index.build(tmp_path)
    assert second.generation == 2
    assert second.previous_generation == 1

    rolled_back = index.rollback(tmp_path)
    assert rolled_back.generation == 1
    assert rolled_back.graph_digest == first.graph_digest
    assert index.analyze(tmp_path).generation == 1

    reloaded = CodeGraphIndex()
    assert reloaded.load(tmp_path).generation == 1
    assert reloaded.rollback(tmp_path).generation == 2


def test_ontology_schema_migration_rebuilds_graph_and_rolls_back(
    tmp_path: Path,
) -> None:
    _write_fixture(tmp_path)
    index = CodeGraphIndex()
    first = index.build(tmp_path)
    assert first.ontology_version == "code-ontology-v2"
    assert "python-ast-v1" in first.extractor_versions

    migrated = index.migrate_schema(tmp_path, "code-ontology-v1")
    assert migrated["current_version"] == "code-ontology-v1"
    assert migrated["previous_version"] == "code-ontology-v2"
    migrated_graph = index.analyze(tmp_path)
    assert migrated_graph.generation == first.generation + 1
    assert migrated_graph.ontology_version == "code-ontology-v1"

    rolled_back = index.rollback_schema(tmp_path)
    assert rolled_back["current_version"] == "code-ontology-v2"
    rebuilt = index.analyze(tmp_path)
    assert rebuilt.generation == migrated_graph.generation + 1
    assert rebuilt.ontology_version == "code-ontology-v2"

    try:
        index.migrate_schema(tmp_path, "unknown-ontology")
    except ValueError as exc:
        assert isinstance(exc, OntologySchemaError)
    else:
        raise AssertionError("unknown ontology schema should fail")
