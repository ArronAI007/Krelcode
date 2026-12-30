"""Error-rate decomposition across LLM, tool and validation events."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.core.layout import WorkspaceLayout
from krelcode.interfaces.webui.store import DashboardStore
from krelcode.observability.models import EventEnvelope, RunManifest
from krelcode.observability.outcomes import build_error_rate_report


def _event(name: str, payload: dict[str, object], sequence: int = 1) -> EventEnvelope:
    return EventEnvelope(
        run_id="run-errors",
        sequence=sequence,
        timestamp=100.0 + sequence,
        kind="event",
        name=name,
        payload=payload,
    )


def test_error_rate_report_classifies_required_failure_dimensions() -> None:
    events = (
        _event("llm_attempt_completed", {
            "outcome": "completed", "error_kind": "",
        }, 1),
        _event("llm_attempt_completed", {
            "outcome": "error",
            "error_kind": "network_unknown",
            "error_type": "TimeoutError",
            "termination": "idle_timeout",
        }, 2),
        _event("llm_attempt_completed", {
            "outcome": "error", "error_kind": "rate_limited",
        }, 3),
        _event("llm_attempt_completed", {
            "outcome": "error",
            "error_kind": "protocol_error",
            "error_type": "LLMStreamProtocolError",
        }, 4),
        _event("tool_call_completed", {
            "is_error": True,
            "execution": {"status": "failure", "error_category": "timeout"},
        }, 5),
        _event("tool_call_completed", {
            "is_error": True,
            "execution": {
                "status": "failure",
                "error_category": "schema_validation",
            },
        }, 6),
        _event("tool_call_completed", {
            "is_error": False,
            "execution": {"status": "success"},
        }, 7),
        _event("acceptance_evaluated", {
            "acceptance": {"passed": False, "verifier_id": "v1"},
        }, 8),
        _event("acceptance_evaluated", {
            "acceptance": {"passed": True, "verifier_id": "v1"},
        }, 9),
    )
    report = build_error_rate_report(events)
    assert report.llm_attempts == 4
    assert report.llm_failures == 3
    assert report.tool_calls == 3
    assert report.tool_failures == 2
    assert report.acceptance_checks == 2
    assert report.acceptance_failures == 1

    categories = {item.code: item for item in report.categories}
    assert categories["timeout"].count == 2
    assert categories["timeout"].denominator == 7
    assert categories["timeout"].rate == 2 / 7
    assert categories["timeout"].sources == {"llm": 1, "tool": 1}
    assert categories["rate_limit"].count == 1
    assert categories["rate_limit"].rate == 0.25
    assert categories["validation_failure"].count == 1
    assert categories["validation_failure"].rate == 0.5
    assert categories["tool_failure"].count == 2
    assert categories["tool_failure"].rate == 2 / 3
    assert categories["model_format_error"].count == 1
    assert categories["model_format_error"].rate == 0.25
    assert categories["llm_failure"].rate == 0.75
    assert categories["tool_timeout"].rate == 1 / 3
    assert categories["tool_validation_failure"].rate == 1 / 3
    assert report.category("timeout") is categories["timeout"]
    payload = report.to_dict()
    assert payload["by_code"]["model_format_error"]["count"] == 1


def test_dashboard_store_exposes_error_rates_from_persisted_events(
    tmp_path: Path,
) -> None:
    layout = WorkspaceLayout.for_workspace(tmp_path)
    run_dir = layout.observability_runs / "run-errors"
    run_dir.mkdir(parents=True)
    (run_dir / "manifest.json").write_text(json.dumps(RunManifest(
        run_id="run-errors",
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
            "outcome": "error", "error_kind": "rate_limited",
        }, 1),
        _event("tool_call_completed", {
            "is_error": True,
            "execution": {"status": "failure", "error_category": "timeout"},
        }, 2),
        _event("acceptance_evaluated", {
            "acceptance": {"passed": False},
        }, 3),
    )
    (run_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(item.to_dict()) for item in envelopes) + "\n",
        encoding="utf-8",
    )
    payload = DashboardStore(tmp_path).error_rates()
    assert payload["llm_attempts"] == 1
    assert payload["tool_calls"] == 1
    assert payload["acceptance_checks"] == 1
    by_code = payload["by_code"]
    assert isinstance(by_code, dict)
    assert by_code["rate_limit"]["rate"] == 1.0
    assert by_code["timeout"]["count"] == 1
    assert by_code["tool_failure"]["rate"] == 1.0
    assert by_code["validation_failure"]["rate"] == 1.0
