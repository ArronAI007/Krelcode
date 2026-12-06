"""Tool-profile selection evaluation is deterministic and capability-aware."""

from __future__ import annotations

from krelcode.benchmarks.coding_eval import _scripted_provider
from krelcode.benchmarks.tool_selection_eval import (
    evaluate_profile,
    evaluate_profiles,
)


def test_team_profile_beats_minimal_on_code_intelligence_tasks():
    minimal = evaluate_profile("minimal")
    team = evaluate_profile("team")
    full = evaluate_profile("full")

    assert (minimal.selected_tools, minimal.passed) == (10, 0)
    assert (team.selected_tools, team.passed) == (15, 3)
    assert (full.selected_tools, full.passed) == (33, 3)
    assert minimal.tool_errors == 3
    assert team.tool_errors == 0
    assert team.tool_selection_errors == 0


def test_report_exposes_schema_cost_and_task_metrics():
    reports = evaluate_profiles(("minimal", "team", "full"))
    payload = [report.as_dict() for report in reports]

    assert [item["profile"] for item in payload] == ["minimal", "team", "full"]
    assert payload[0]["schema_tokens"] < payload[1]["schema_tokens"]
    assert payload[1]["schema_tokens"] < payload[2]["schema_tokens"]
    assert all(item["total"] == 3 for item in payload)


def test_live_mode_accepts_injected_provider_factory():
    report = evaluate_profile(
        "team",
        provider_factory=lambda task: _scripted_provider(task),
        mode="live",
    )
    assert report.mode == "live"
    assert report.passed == 3
    assert report.as_dict()["mode"] == "live"
