"""Retry rate and retry success rate aggregation from persisted events."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.core.layout import WorkspaceLayout
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.projection import build_retry_rate_report


def _event(
    name: str,
    payload: dict[str, object],
    sequence: int,
) -> EventEnvelope:
    return EventEnvelope(
        run_id="run-retry",
        sequence=sequence,
        timestamp=100.0 + sequence,
        kind="event",
        name=name,
        payload=payload,
    )


def test_retry_rate_report_computes_llm_tool_and_overall_rates() -> None:
    events = (
        _event("llm_attempt_completed", {
            "call_id": "call-1", "attempt_index": 0, "outcome": "error",
            "error_kind": "rate_limited",
        }, 1),
        _event("llm_attempt_completed", {
            "call_id": "call-1", "attempt_index": 1, "outcome": "completed",
        }, 2),
        _event("llm_attempt_completed", {
            "call_id": "call-2", "attempt_index": 0, "outcome": "completed",
        }, 3),
        _event("llm_attempt_completed", {
            "call_id": "call-3", "attempt_index": 0, "outcome": "error",
            "error_kind": "server_transient",
        }, 4),
        _event("llm_attempt_completed", {
            "call_id": "call-3", "attempt_index": 1, "outcome": "error",
            "error_kind": "server_transient",
        }, 5),
        _event("tool_call_completed", {
            "is_error": False,
            "execution": {"status": "success"},
            "diagnostics": {
                "l1_retried": True, "l1_retry_attempts": 2,
            },
        }, 6),
        _event("tool_call_completed", {
            "is_error": False,
            "execution": {"status": "success"},
            "diagnostics": {},
        }, 7),
        _event("tool_call_completed", {
            "is_error": True,
            "execution": {"status": "failure"},
            "diagnostics": {
                "l1_retried": True, "l1_retry_attempts": 2,
            },
        }, 8),
        _event("recovery_decided", {
            "failure_class": "transient_provider",
            "strategy": "bounded_backoff",
            "reason": "retry once",
            "retryable": True,
        }, 9),
        _event("recovery_decided", {
            "failure_class": "no_progress",
            "strategy": "fail",
            "reason": "stop",
            "retryable": False,
        }, 10),
    )
    report = build_retry_rate_report(events)
    assert report.llm_calls == 3
    assert report.llm_attempts == 5
    assert report.llm_retried_calls == 2
    assert report.llm_retry_attempts == 2
    assert report.llm_retry_successes == 1
    assert report.llm_retry_rate == 2 / 3
    assert report.llm_retry_success_rate == 0.5
    assert report.llm_retry_attempt_rate == 2 / 5
    assert report.tool_calls == 3
    assert report.tool_retried_calls == 2
    assert report.tool_retry_attempts == 2
    assert report.tool_retry_successes == 1
    assert report.tool_retry_rate == 2 / 3
    assert report.tool_retry_success_rate == 0.5
    assert report.recovery_decisions == 2
    assert report.retry_decisions == 1
    assert report.retry_rate == 4 / 6
    assert report.retry_success_rate == 2 / 4
    payload = report.to_dict()
    assert payload["retry_rate"] == 4 / 6
    assert payload["retry_success_rate"] == 0.5
    assert payload["llm"]["retried_calls"] == 2
    assert payload["tool"]["retry_successes"] == 1


def test_dashboard_store_exposes_retry_rates(tmp_path: Path) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    run_dir = layout.observability_runs / "run-retry"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps(RunManifest(
        run_id="run-retry",
        started_at=99.0,
        workspace_root=str(tmp_path),
        code_version="1",
        provider="openai",
        model="gpt-5",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
    ).to_dict()), encoding="utf-8")
    envelopes = (
        _event("llm_attempt_completed", {
            "call_id": "call-dashboard",
            "attempt_index": 0,
            "outcome": "error",
            "error_kind": "server_transient",
        }, 1),
        _event("llm_attempt_completed", {
            "call_id": "call-dashboard",
            "attempt_index": 1,
            "outcome": "completed",
        }, 2),
    )
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(item.to_dict()) for item in envelopes) + "\n",
        encoding="utf-8",
    )
    payload = DashboardStore(tmp_path).retry_rates()
    assert payload["llm_calls"] == 1
    assert payload["llm_attempts"] == 2
    assert payload["llm_retried_calls"] == 1
    assert payload["llm_retry_successes"] == 1
    assert payload["llm_retry_rate"] == 1.0
    assert payload["llm_retry_success_rate"] == 1.0
    assert payload["retry_rate"] == 1.0
    assert payload["retry_success_rate"] == 1.0
