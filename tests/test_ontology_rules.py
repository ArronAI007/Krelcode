"""Deterministic ontology rules and unified graph evidence tests."""

from __future__ import annotations

from pathlib import Path

from krelcode.contracts.ontology import OntologyRuleStatus
from krelcode.contracts.state_objects import SemanticEntityType
from krelcode.execution.tools.code_graph import CodeGraphIndex, impacted_entities
from krelcode.execution.tools.ontology_rules import DEFAULT_ONTOLOGY_RULES, build_ontology_evidence, evaluate_ontology_rules


def _fixture(root: Path) -> None:
    (root / "src").mkdir()
    (root / "tests").mkdir()
    (root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "util.py").write_text(
        "def helper():\n    return 1\n",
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


def test_rules_and_unified_evidence_share_graph_paths(tmp_path: Path) -> None:
    _fixture(tmp_path)
    snapshot = CodeGraphIndex().build(tmp_path)
    target = next(
        entity for entity in snapshot.entities
        if SemanticEntityType(entity.entity_type).value == "symbol"
        and entity.name == "run"
    )
    impacted = impacted_entities(
        snapshot, (target.entity_id,), max_depth=3)
    results = evaluate_ontology_rules(snapshot, (target,), impacted)
    by_id = {item.rule_id: item for item in results}

    assert by_id["impact-path-evidence"].status is OntologyRuleStatus.PASS
    assert by_id["changed-symbol-has-test"].status is OntologyRuleStatus.PASS
    assert by_id["internal-imports-resolve"].status is OntologyRuleStatus.PASS
    evidence = build_ontology_evidence(
        (target,), impacted, DEFAULT_ONTOLOGY_RULES, results)
    path_evidence = [
        item for item in evidence if item.kind == "relation-path"
    ]
    rule_evidence = [
        item for item in evidence if item.kind == "rule-result"
    ]
    assert path_evidence
    assert all(item.relation_ids for item in path_evidence)
    assert all(item.source and item.digest for item in path_evidence)
    assert len(rule_evidence) == len(DEFAULT_ONTOLOGY_RULES)


def test_changed_symbol_rule_fails_without_verifying_test(
    tmp_path: Path,
) -> None:
    _fixture(tmp_path)
    snapshot = CodeGraphIndex().build(tmp_path)
    target = next(
        entity for entity in snapshot.entities
        if SemanticEntityType(entity.entity_type).value == "symbol"
        and entity.name == "helper"
    )
    impacted = impacted_entities(
        snapshot, (target.entity_id,), max_depth=3)
    results = evaluate_ontology_rules(snapshot, (target,), impacted)

    changed = next(
        item for item in results
        if item.rule_id == "changed-symbol-has-test")
    assert changed.status is OntologyRuleStatus.FAIL
    assert "helper" in changed.statement
