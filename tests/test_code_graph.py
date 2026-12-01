"""Incremental code graph and impact-analysis tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Mapping, cast

from krelcode.contracts.json import JsonObject
from krelcode.contracts.state_objects import (
    SemanticEntityType,
    SemanticRelationType,
)
from krelcode.contracts.tool import ToolContext
from krelcode.tools.code_graph import (
    CodeGraphIndex,
    CodeImpactTool,
    impacted_entities,
)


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
