"""Trace Diff / Divergence Analysis (read-only success vs failed comparison)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from krelcode.interfaces.webui.server import DashboardHTTPServer
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability import build_semantic_trace, build_trace_diff_report
from krelcode.observability.models import EventEnvelope, RunManifest

TRACE_ID = "a" * 32
TOKEN = "TEST-TOKEN-TRACE-DIFF"


def _event(
    sequence: int,
    timestamp: float,
    name: str,
    kind: str,
    *,
    run_id: str,
    payload: dict[str, object] | None = None,
    turn_id: str = "turn-1",
    session_id: str = "session-1",
) -> EventEnvelope:
    return EventEnvelope(
        run_id=run_id,
        sequence=sequence,
        timestamp=timestamp,
        source_timestamp=timestamp,
        observed_at=timestamp,
        event_id=f"{run_id}-event-{sequence}",
        trace_id=TRACE_ID,
        session_id=session_id,
        turn_id=turn_id,
        kind=kind,
        name=name,
        payload=payload or {},
    )


def _events(
    run_id: str,
    *,
    failed: bool = False,
    input_text: str = "fix bug",
    workflow: dict[str, object] | None = None,
    tool_name: str = "read_file",
    arguments: dict[str, object] | None = None,
    extra_tool: bool = False,
) -> list[EventEnvelope]:
    workflow_payload = workflow or {
        "id": "bug-fix",
        "title": "Bug fix",
        "task_type": "bug_fix",
    }
    tool_args = arguments if arguments is not None else {"path": "x.py"}
    events = [
        _event(1, 10.0, "run_started", "run", run_id=run_id, payload={
            "input": input_text,
            "task_id": "task-1",
            "workflow": workflow_payload,
        }),
        _event(2, 10.1, "step_started", "step", run_id=run_id, payload={"step": 1}),
        _event(3, 10.2, "llm_attempt_completed", "model", run_id=run_id, payload={
            "call_id": "call-1",
            "attempt_id": "attempt-1",
            "provider": "mock",
            "model": "mock-model",
            "outcome": "completed",
            "started_at": 10.2,
            "finished_at": 11.0,
            "output_tokens": 4,
        }),
        _event(4, 11.1, "tool_call_started", "tool", run_id=run_id, payload={
            "tool_call": {
                "id": "tool-1", "name": tool_name, "arguments": tool_args},
        }),
        _event(5, 11.5, "tool_call_completed", "tool", run_id=run_id, payload={
            "tool_call": {"id": "tool-1", "name": tool_name},
            "is_error": failed,
            "execution": {
                "status": "failed" if failed else "success",
                "started_at": 11.1,
                "ended_at": 11.5,
                "error_category": "timeout" if failed else "",
            },
        }),
    ]
    if extra_tool:
        events.extend([
            _event(6, 11.6, "tool_call_started", "tool", run_id=run_id, payload={
                "tool_call": {
                    "id": "tool-2", "name": "run_command",
                    "arguments": {"command": "pytest"},
                },
            }),
            _event(7, 11.8, "tool_call_completed", "tool", run_id=run_id, payload={
                "tool_call": {"id": "tool-2", "name": "run_command"},
                "is_error": False,
                "execution": {
                    "status": "success",
                    "started_at": 11.6,
                    "ended_at": 11.8,
                },
            }),
        ])
    events.append(_event(
        len(events) + 1, 12.0,
        "run_failed" if failed else "run_finished", "run",
        run_id=run_id,
        payload={"reason": "boom"} if failed else {},
    ))
    return events


def _report(
    success_events: list[EventEnvelope],
    failed_events: list[EventEnvelope],
    *,
    success_manifest: dict[str, object] | None = None,
    failed_manifest: dict[str, object] | None = None,
    success_business_status: str = "",
    failed_business_status: str = "",
):
    return build_trace_diff_report(
        build_semantic_trace(success_events),
        build_semantic_trace(failed_events),
        success_events=success_events,
        failed_events=failed_events,
        success_manifest=success_manifest,
        failed_manifest=failed_manifest,
        success_business_status=success_business_status,
        failed_business_status=failed_business_status,
    )


def test_trace_diff_finds_shared_prefix_and_causal_tool_failure() -> None:
    success_events = _events("run-success")
    failed_events = _events("run-failed", failed=True)
    report = _report(
        success_events,
        failed_events,
        success_manifest={
            "run_id": "run-success", "provider": "mock",
            "model": "mock-model", "session_id": "session-1",
        },
        failed_manifest={
            "run_id": "run-failed", "provider": "mock",
            "model": "mock-model", "session_id": "session-1",
        },
    )
    assert report.comparability.comparable is True
    assert report.comparability.same_session is True
    assert report.comparability.same_workflow is True
    assert report.comparability.same_input is True
    assert report.comparability.success_status == "succeeded"
    assert report.comparability.failed_status == "failed"

    assert len(report.shared_prefix) == 1
    assert report.shared_prefix[0].success is not None
    assert report.shared_prefix[0].success.kind == "LLM"

    divergence = report.divergence
    assert divergence is not None
    assert divergence.type == "tool_failure"
    assert divergence.causal is True
    assert divergence.success is not None
    assert divergence.failed is not None
    assert divergence.success.status == "succeeded"
    assert divergence.failed.status == "failed"
    assert divergence.evidence["failed_span_id"] == divergence.failed.span_id
    assert report.failure_propagation
    assert report.failure_propagation[0].kind == "TOOL"
    assert report.only_in_success == ()
    assert report.only_in_failed == ()
    assert len(report.changed) == 1


def test_trace_diff_detects_tool_selection_and_extra_failed_stage() -> None:
    success_events = _events("run-success")
    failed_events = _events(
        "run-failed", tool_name="write_file", extra_tool=True)
    report = _report(success_events, failed_events)
    divergence = report.divergence
    assert divergence is not None
    assert divergence.type == "tool_selection"
    assert divergence.failed is not None
    assert divergence.failed.kind == "TOOL"
    assert any(
        pair.relation == "only_failed"
        and pair.failed is not None
        and pair.failed.kind == "TOOL"
        for pair in report.only_in_failed
    )


def test_trace_diff_detects_tool_arguments_difference_by_digest() -> None:
    success_events = _events("run-success", arguments={"path": "a.py"})
    failed_events = _events("run-failed", arguments={"path": "b.py"})
    report = _report(success_events, failed_events)
    assert report.divergence is not None
    assert report.divergence.type == "tool_arguments"


def test_trace_diff_reports_comparability_warnings_and_config_diff() -> None:
    success_events = _events(
        "run-success", input_text="fix bug",
        workflow={"id": "bug-fix", "title": "Bug fix", "task_type": "bug_fix"},
    )
    failed_events = _events(
        "run-failed", input_text="write docs",
        workflow={"id": "code-review", "title": "Review", "task_type": "code_review"},
    )
    report = _report(
        success_events,
        failed_events,
        success_manifest={
            "run_id": "run-success", "provider": "mock", "model": "small",
            "session_id": "session-a",
        },
        failed_manifest={
            "run_id": "run-failed", "provider": "other", "model": "large",
            "session_id": "session-b",
        },
    )
    comp = report.comparability
    assert comp.comparable is False
    assert comp.same_session is False
    assert comp.same_workflow is False
    assert comp.same_input is False
    assert "input_mismatch" in comp.warnings
    assert any(item.startswith("workflow_mismatch") for item in comp.warnings)
    assert "config_differences" in comp.warnings
    assert any(item.startswith("provider:") for item in comp.config_differences)
    assert any(item.startswith("model:") for item in comp.config_differences)


def test_trace_diff_reports_outcome_divergence_when_stages_match() -> None:
    events = _events("run-1")
    report = _report(
        events, events,
        success_business_status="success",
        failed_business_status="failure",
    )
    assert report.divergence is not None
    assert report.divergence.type == "acceptance_outcome"
    assert report.divergence.causal is False
    assert report.alignments
    assert all(pair.relation == "match" for pair in report.alignments)


def _write_run(
    workspace: Path,
    *,
    run_id: str,
    events: list[EventEnvelope],
) -> None:
    run_dir = workspace / ".krelcode" / "observability" / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = RunManifest(
        run_id=run_id,
        started_at=events[0].timestamp,
        workspace_root=str(workspace),
        code_version="test",
        provider="mock",
        model="mock-model",
        run_mode="test",
        permission_mode="default",
        config_hash="c",
        tool_catalog_hash="t",
        session_id="session-1",
    )
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest.to_dict()), encoding="utf-8")
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(event.to_dict()) for event in events) + "\n",
        encoding="utf-8",
    )


def test_dashboard_store_and_http_api_trace_diff(tmp_path: Path) -> None:
    _write_run(tmp_path, run_id="run-success", events=_events("run-success"))
    _write_run(
        tmp_path, run_id="run-failed",
        events=_events("run-failed", failed=True),
    )
    store = DashboardStore(tmp_path)
    report = store.trace_diff("run-success", "run-failed")
    assert report["success_run_id"] == "run-success"
    assert report["failed_run_id"] == "run-failed"
    assert report["comparability"]["comparable"] is True
    assert report["divergence"]["type"] == "tool_failure"
    with pytest.raises(ValueError):
        store.trace_diff("run-success", "run-success")

    instance = DashboardHTTPServer(("127.0.0.1", 0), store, TOKEN)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{instance.server_address[1]}"
    try:
        request = urllib.request.Request(
            f"{base}/api/v1/trace-diff?success_run_id=run-success"
            f"&failed_run_id=run-failed&token={TOKEN}")
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert body["divergence"]["type"] == "tool_failure"
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(
                f"{base}/api/v1/trace-diff?success_run_id=run-success"
                f"&failed_run_id=missing&token={TOKEN}",
                timeout=5)
        assert exc_info.value.code == 404
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(
                f"{base}/api/v1/trace-diff?success_run_id=run-success"
                f"&failed_run_id=run-success&token={TOKEN}",
                timeout=5)
        assert exc_info.value.code == 400
    finally:
        instance.shutdown()
        thread.join(timeout=5)
