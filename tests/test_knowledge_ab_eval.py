"""Coding-agent Knowledge A/B evaluation tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from krelcode.contracts.knowledge import (
    KnowledgeQuery,
    KnowledgeSearchResult,
)
from krelcode.knowledge.ab_eval import (
    KnowledgeABObservation,
    KnowledgeABTaskCase,
    evaluate_knowledge_ab,
)
from krelcode.knowledge.local import LocalKnowledgeBase


def _knowledge_base(root: Path) -> LocalKnowledgeBase:
    directory = root / ".krelcode" / "knowledge"
    directory.mkdir(parents=True)
    (directory / "verification.md").write_text(
        "# Verification\n\nRun pytest before delivery.",
        encoding="utf-8",
    )
    (directory / "verification.md.meta.json").write_text(
        json.dumps({
            "title": "Verification",
            "authority_level": "authoritative",
            "tags": ["testing"],
        }),
        encoding="utf-8",
    )
    return LocalKnowledgeBase(root, home=root / "home")


def test_knowledge_ab_reports_task_file_edit_tool_token_and_latency_metrics(
    tmp_path: Path,
) -> None:
    base = _knowledge_base(tmp_path)
    probe = base.search(KnowledgeQuery(query="pytest", limit=1))
    document_id = probe.hits[0].document.document_id
    case = KnowledgeABTaskCase(
        case_id="run-tests",
        prompt="Which pytest command verifies the project?",
        expected_terms=("pytest",),
        expected_source_files=("verification.md",),
        expected_edited_files=("tests/test_feature.py",),
        forbidden_files=("package.json",),
        expected_document_ids=(document_id,),
    )

    async def executor(
        _case: KnowledgeABTaskCase,
        result: KnowledgeSearchResult,
    ) -> KnowledgeABObservation:
        if not result.hits:
            return KnowledgeABObservation(
                answer="unknown",
                tool_calls=3,
                edited_files=("package.json",),
            )
        return KnowledgeABObservation(
            answer=result.hits[0].chunk.content,
            tool_calls=1,
            token_estimate=12,
            edited_files=("tests/test_feature.py",),
        )

    report = asyncio.run(evaluate_knowledge_ab(
        base,
        (case,),
        executor,
        repetitions=2,
        project_id=str(tmp_path),
    ))

    assert len(report.cases) == 4
    assert report.baseline_success_rate == 0.0
    assert report.knowledge_success_rate == 1.0
    assert report.task_uplift_points == 100.0
    assert report.retrieved_file_recall == 1.0
    assert report.retrieved_document_recall == 1.0
    assert report.baseline_edited_file_recall == 0.0
    assert report.knowledge_edited_file_recall == 1.0
    assert report.baseline_incorrect_edit_rate == 1.0
    assert report.knowledge_incorrect_edit_rate == 0.0
    assert report.knowledge_average_tool_calls < (
        report.baseline_average_tool_calls)
    assert report.knowledge_average_tokens == 12.0
    assert report.knowledge_p99_latency_ms >= (
        report.knowledge_p95_latency_ms)
    path = report.write(tmp_path / "knowledge-ab.json")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["task_uplift_points"] == 100.0
    assert "Run pytest before delivery" not in path.read_text(encoding="utf-8")


def test_unexpected_edit_is_counted_as_incorrect(tmp_path: Path) -> None:
    base = _knowledge_base(tmp_path)
    case = KnowledgeABTaskCase(
        case_id="unexpected-edit",
        prompt="How should this project be verified?",
        expected_terms=("pytest",),
        expected_edited_files=("tests/test_feature.py",),
    )

    async def executor(
        _case: KnowledgeABTaskCase,
        result: KnowledgeSearchResult,
    ) -> KnowledgeABObservation:
        return KnowledgeABObservation(
            answer=result.hits[0].chunk.content if result.hits else "",
            edited_files=(
                "tests/test_feature.py",
                "src/unrelated.py",
            ),
        )

    report = asyncio.run(evaluate_knowledge_ab(
        base,
        (case,),
        executor,
        project_id=str(tmp_path),
    ))

    knowledge = next(
        item for item in report.cases if item.knowledge_enabled)
    assert knowledge.incorrect_edits == ("src/unrelated.py",)
    assert report.knowledge_incorrect_edit_rate == 0.5
