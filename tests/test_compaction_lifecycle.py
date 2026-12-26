"""Commit, validate and continuation coverage for context compaction."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from krelcode.decision.agent.context.compact_summary import CompactSummary, summary_from_history
from krelcode.decision.agent.context.compact_summary_audit import CompactionCoverage
from krelcode.decision.agent.context.compact_summary_values import CompactTestStatus
from krelcode.decision.agent.context.compaction_lifecycle import CompactionCommitSnapshot, apply_compaction_coverage, evaluate_compaction_quality, merge_compaction_summaries
from krelcode.decision.agent.turn.entry.query import QueryEvent
from krelcode.core.context_events import CompactionValidated
from krelcode.core.messages import Message
from krelcode.state.session.stream_json import StreamJsonEncoder, StreamJsonMetadata


def _commit(*, path: str) -> CompactionCommitSnapshot:
    return CompactionCommitSnapshot(
        goal="ship compaction lifecycle",
        acceptance_criteria=("all context tests pass",),
        critical_constraints=("never erase the original goal",),
        decisions=("use deterministic commit facts",),
        confirmed_facts=("the provider accepted the tool result",),
        failed_attempts=("network:timeout",),
        tests=(CompactTestStatus("pytest context", "passed", "exit 0"),),
        plan={
            "nodes": [{
                "objective": "verify stream event",
                "status": "pending",
            }],
        },
        permission_mode="default",
        source_refs=(f"file:{path}",),
    )


def test_quality_report_accepts_complete_authoritative_summary(
    tmp_path: Path,
) -> None:
    (tmp_path / "artifact.txt").write_text("evidence\n", encoding="utf-8")
    commit = _commit(path="artifact.txt")
    summary = commit.to_compact_summary(compacted_messages=4)

    report = evaluate_compaction_quality(
        commit=commit,
        summary=summary,
        middle=(),
        before_tokens=400,
        after_tokens=80,
        rehydration_tokens=20,
        workspace_root=tmp_path,
    )

    assert report.passed is True
    assert report.fact_retention_rate == 1.0
    assert report.contradiction_count == 0
    assert report.reference_availability_rate == 1.0
    assert report.continuation_ready is True
    assert report.net_savings_tokens == 300
    assert report.continue_success_status == "pending_runtime_evaluation"


def test_quality_report_detects_lost_facts_conflicts_and_broken_refs(
    tmp_path: Path,
) -> None:
    commit = _commit(path="missing.txt")
    summary = CompactSummary(
        goal="ship compaction lifecycle",
        next_steps=("continue",),
        tests=(CompactTestStatus("pytest context", "failed"),),
        coverage=CompactionCoverage(
            source_refs=("file:missing.txt",),
        ),
    )

    report = evaluate_compaction_quality(
        commit=commit,
        summary=summary,
        middle=(),
        before_tokens=400,
        after_tokens=100,
        workspace_root=tmp_path,
    )

    assert report.passed is False
    assert report.fact_retention_rate == 0.0
    assert "use deterministic commit facts" in report.missing_facts
    assert "the provider accepted the tool result" in report.missing_facts
    assert report.contradiction_count == 1
    assert report.unavailable_references == ("file:missing.txt",)


def test_authoritative_facts_override_model_summary_conflicts() -> None:
    commit = _commit(path="artifact.txt")
    authoritative = commit.to_compact_summary(compacted_messages=2)
    model = CompactSummary(
        goal="model rewrote the task",
        tests=(CompactTestStatus("pytest context", "failed"),),
    )
    merged = merge_compaction_summaries(
        previous=None,
        authoritative=authoritative,
        working=CompactSummary(),
        history=CompactSummary(),
        model=model,
    )

    assert merged.goal == commit.goal
    assert merged.tests[0].status == "passed"
    assert merged.decisions == commit.decisions


def test_compaction_coverage_accumulates_and_round_trips() -> None:
    first = CompactSummary(goal="first").with_coverage(
        start=0,
        end=4,
        digest="first",
        source_refs=("file:first.py",),
    )
    merged = apply_compaction_coverage(
        first,
        middle=(Message.user("next"), Message.assistant("done")),
        compacted_messages=6,
    )

    assert merged.coverage_start == 0
    assert merged.coverage_end == 6
    assert set(merged.source_refs) == {"file:first.py"}
    assert CompactSummary.from_dict(merged.as_dict()).coverage == merged.coverage
    restored = summary_from_history((replace(
        Message.user(merged.render()),
        provider_meta={"compact_coverage": merged.coverage.as_dict()},
    ),))
    assert restored is not None
    assert restored.coverage == merged.coverage


def test_compaction_validated_event_is_stream_json_compatible() -> None:
    event = CompactionValidated({
        "passed": True,
        "fact_retention_rate": 1.0,
        "summary_digest": "abc",
    })
    payload = StreamJsonEncoder(StreamJsonMetadata(
        session_id="session-1",
        cwd="/tmp",
        provider="mock",
        model="mock-model",
    )).encode(QueryEvent("turn-1", 1, event))

    assert payload["type"] == "compact"
    assert payload["subtype"] == "validated"
    assert payload["quality"]["passed"] is True
