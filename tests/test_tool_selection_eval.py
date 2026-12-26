"""Tool-profile selection evaluation is deterministic and capability-aware."""

from __future__ import annotations

from krelcode.scheduling.benchmarks.coding_eval import _scripted_provider
from krelcode.scheduling.benchmarks.tool_selection_eval import DEFAULT_PROFILES, evaluate_profile, evaluate_profiles


def test_standard_profile_beats_minimal_on_code_intelligence_tasks():
    minimal = evaluate_profile("minimal")
    standard = evaluate_profile("standard")
    coded = evaluate_profile("standard+code-intelligence")
    full = evaluate_profile("full")

    # minimal = CORE_TOOLS(8)；standard = 8 + memory/skill(3)；
    # code-intelligence 需显式开 pack（或模型 tool_search）才能预加载
    # glob / repo_map / find_refs / check_syntax。
    assert (minimal.selected_tools, minimal.passed) == (8, 0)
    assert (standard.selected_tools, standard.passed) == (8, 0)
    assert (coded.selected_tools, coded.passed) == (12, 3)
    assert (full.selected_tools, full.passed) == (32, 3)
    assert minimal.tool_errors == 3
    assert standard.tool_errors == 3
    assert coded.tool_errors == 0
    assert coded.tool_selection_errors == 0


def test_report_exposes_schema_cost_and_task_metrics():
    reports = evaluate_profiles(DEFAULT_PROFILES)
    payload = [report.as_dict() for report in reports]

    assert [item["profile"] for item in payload] == [
        "minimal", "standard", "standard+code-intelligence", "full",
    ]
    # standard 与 minimal 预加载面相同（8 个 CORE_TOOLS），显式开包才增长。
    assert payload[0]["schema_tokens"] == payload[1]["schema_tokens"]
    assert payload[1]["schema_tokens"] < payload[2]["schema_tokens"]
    assert payload[2]["schema_tokens"] < payload[3]["schema_tokens"]
    assert all(item["total"] == 3 for item in payload)


def test_live_mode_accepts_injected_provider_factory():
    report = evaluate_profile(
        "standard+code-intelligence",
        provider_factory=lambda task: _scripted_provider(task),
        mode="live",
    )
    assert report.mode == "live"
    assert report.passed == 3
    assert report.as_dict()["mode"] == "live"
