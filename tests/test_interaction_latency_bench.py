"""Interaction-latency benchmark: metrics, gate and content-light baseline."""

from __future__ import annotations

import json
from pathlib import Path

from krelcode.benchmarks.interaction_latency import (
    DEFAULT_BASELINE,
    LATENCY_KEYS,
    TOKEN_KEYS,
    collect_metrics,
    default_tool_names,
    evaluate_gate,
)


def _baseline(**overrides: object) -> dict[str, object]:
    metrics: dict[str, object] = {
        "cli_import_ms": 100.0,
        "turn_ms": 10.0,
        "command_ms": 1.0,
        "default_prompt_tokens": 1000,
    }
    base: dict[str, object] = {
        "version": 1,
        "metrics": metrics,
        "max_default_tools": 8,
        "max_ratio": 2.0,
    }
    base.update(overrides)
    return base


def test_collect_metrics_uses_median_and_default_surface():
    metrics = collect_metrics(
        samples=3,
        cli_import_samples=2,
        warmup=False,
        cli_import_sampler=lambda: 100.0,
        turn_sampler=iter([1.0, 2.0, 5.0]).__next__,
        command_sampler=iter([0.5, 0.7, 0.9]).__next__,
    )
    assert metrics["cli_import_ms"] == 100.0
    assert metrics["turn_ms"] == 2.0
    assert metrics["command_ms"] == 0.7
    assert metrics["default_tool_count"] == 8
    assert int(metrics["default_prompt_tokens"]) > 0


def test_default_surface_is_the_eight_core_tools():
    names = default_tool_names()
    assert len(names) == 8
    assert "spawn_agent" not in names
    assert "browser_open" not in names


def test_gate_passes_within_baseline_envelope():
    metrics = {
        "cli_import_ms": 120.0,
        "turn_ms": 12.0,
        "command_ms": 1.5,
        "default_tool_count": 8,
        "default_prompt_tokens": 1200,
    }
    result = evaluate_gate(metrics, _baseline())
    assert result.ok
    assert result.violations == ()


def test_gate_fails_closed_on_regression_and_missing_metrics():
    regressed = {
        "cli_import_ms": 250.0,
        "turn_ms": 10.0,
        "command_ms": 1.0,
        "default_tool_count": 8,
        "default_prompt_tokens": 1000,
    }
    result = evaluate_gate(regressed, _baseline())
    assert not result.ok
    assert any("cli_import_ms" in item for item in result.violations)

    missing = {
        "cli_import_ms": 100.0,
        "turn_ms": 10.0,
        "command_ms": 1.0,
        "default_tool_count": 8,
    }
    missing_result = evaluate_gate(missing, _baseline())
    assert not missing_result.ok
    assert any("default_prompt_tokens" in item for item in missing_result.violations)

    bad_baseline = evaluate_gate(regressed, {"version": 1})
    assert not bad_baseline.ok
    assert any("metrics missing" in item for item in bad_baseline.violations)


def test_gate_fails_when_default_tool_surface_grows():
    metrics = {
        "cli_import_ms": 100.0,
        "turn_ms": 10.0,
        "command_ms": 1.0,
        "default_tool_count": 9,
        "default_prompt_tokens": 1000,
    }
    result = evaluate_gate(metrics, _baseline())
    assert not result.ok
    assert any("default_tool_count" in item for item in result.violations)


def test_checked_in_baseline_is_content_light_and_well_formed():
    payload = json.loads(DEFAULT_BASELINE.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert set(payload) == {"version", "metrics", "max_default_tools", "max_ratio"}
    assert set(payload["metrics"]) == {*LATENCY_KEYS, *TOKEN_KEYS}
    for key, value in payload["metrics"].items():
        assert isinstance(value, (int, float)), key
        assert value > 0, key
    assert payload["max_default_tools"] == 8
    text = DEFAULT_BASELINE.read_text(encoding="utf-8")
    for forbidden in ("sys.path", "/Users/", "SYS"):
        assert forbidden not in text
