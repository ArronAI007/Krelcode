"""Coding-agent memory A/B evaluation tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from krelcode.session.memory import MemoryStore
from krelcode.session.memory_ab_eval import (
    MemoryABObservation,
    MemoryABTaskCase,
    coding_agent_memory_ab_suite,
    evaluate_memory_ab,
)


def test_memory_ab_reports_task_uplift_not_just_hits(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")
    test_memory = store.add(
        "Verification command is pytest after every change.",
        scope="project",
        memory_type="project",
        why="test gate",
        how_to_apply="run pytest",
    )
    style_memory = store.add(
        "Prefer small functions in production code.",
        scope="user",
        memory_type="user",
    )
    suite = coding_agent_memory_ab_suite({
        "test_command": test_memory.id,
        "coding_style": style_memory.id,
    })
    calls: list[tuple[str, tuple[str, ...]]] = []

    async def executor(case, memories):
        calls.append((case.case_id, tuple(item.id for item in memories)))
        if not memories:
            return MemoryABObservation(
                answer="insufficient context",
                tool_calls=2,
            )
        return MemoryABObservation(
            answer=" ".join(item.text for item in memories),
            tool_calls=1,
        )

    report = asyncio.run(evaluate_memory_ab(
        store,
        suite,
        executor,
        project_id=str(tmp_path),
    ))

    assert len(calls) == len(suite) * 2
    assert report.baseline_success_rate == 0.0
    assert report.memory_success_rate == 1.0
    assert report.task_uplift_points == 100.0
    assert report.retrieval_recall == 1.0
    assert report.contamination_rate == 0.0
    assert report.memory_average_tool_calls < (
        report.baseline_average_tool_calls)
    assert report.memory_p95_latency_ms >= 0
    assert report.memory_p99_latency_ms >= report.memory_p95_latency_ms
    path = report.write(tmp_path / "memory-ab.json")
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["task_uplift_points"] == 100.0
    assert "Verification command is pytest" not in path.read_text(
        encoding="utf-8")


def test_memory_ab_penalizes_forbidden_fact_contamination(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path, user_path=tmp_path / "user-memory.jsonl")
    entry = store.add(
        "Use the old client before migration.",
        scope="project",
        memory_type="reference",
    )
    case = MemoryABTaskCase(
        case_id="stale-guidance",
        prompt="Which client should be used?",
        expected_terms=("async client",),
        forbidden_terms=("old client",),
        expected_memory_ids=(entry.id,),
    )

    async def executor(_case, memories):
        return MemoryABObservation(
            answer=" ".join(item.text for item in memories),
        )

    report = asyncio.run(evaluate_memory_ab(
        store,
        (case,),
        executor,
        project_id=str(tmp_path),
    ))

    assert report.memory_success_rate == 0.0
    assert report.contamination_rate == 1.0
