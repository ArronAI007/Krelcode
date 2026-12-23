"""Interaction-latency benchmark: metrics, gate and content-light baseline."""

from __future__ import annotations

import json

from krelcode.benchmarks.interaction_latency import (
    DEFAULT_BASELINE,
    LATENCY_KEYS,
    RATIO_KEYS,
    collect_metrics,
    default_tool_names,
    evaluate_gate,
)


def _baseline(**overrides: object) -> dict[str, object]:
    metrics: dict[str, object] = {
        "fast_path_ms": 100.0,
        "app_facade_import_ms": 100.0,
        "full_cli_import_ms": 1000.0,
        "turn_ms": 10.0,
        "command_ms": 1.0,
        "runtime_task_persist_ms": 5.0,
        "runtime_task_ephemeral_ms": 3.0,
        "loaded_modules": 900,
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


def _metrics(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "fast_path_ms": 100.0,
        "app_facade_import_ms": 100.0,
        "full_cli_import_ms": 1000.0,
        "turn_ms": 10.0,
        "command_ms": 1.0,
        "runtime_task_persist_ms": 5.0,
        "runtime_task_ephemeral_ms": 3.0,
        "default_tool_count": 8,
        "loaded_modules": 920,
        "default_prompt_tokens": 1000,
    }
    values.update(overrides)
    return values


def test_collect_metrics_uses_median_and_default_surface():
    metrics = collect_metrics(
        samples=3,
        import_samples=2,
        warmup=False,
        fast_path_sampler=lambda: 50.0,
        app_facade_sampler=lambda: 40.0,
        full_cli_sampler=lambda: 800.0,
        turn_sampler=iter([1.0, 2.0, 5.0]).__next__,
        command_sampler=iter([0.5, 0.7, 0.9]).__next__,
        task_persist_sampler=lambda: 6.0,
        task_ephemeral_sampler=lambda: 4.0,
        loaded_modules_sampler=lambda: 900.0,
    )
    assert metrics["fast_path_ms"] == 50.0
    assert metrics["app_facade_import_ms"] == 40.0
    assert metrics["full_cli_import_ms"] == 800.0
    assert metrics["turn_ms"] == 2.0
    assert metrics["command_ms"] == 0.7
    assert metrics["runtime_task_persist_ms"] == 6.0
    assert metrics["runtime_task_ephemeral_ms"] == 4.0
    assert metrics["default_tool_count"] == 8
    assert metrics["loaded_modules"] == 900
    assert int(metrics["default_prompt_tokens"]) > 0


def test_default_surface_is_the_eight_core_tools():
    names = default_tool_names()
    assert len(names) == 8
    assert "spawn_agent" not in names
    assert "browser_open" not in names


def test_gate_passes_within_baseline_envelope():
    result = evaluate_gate(_metrics(), _baseline())
    assert result.ok
    assert result.violations == ()


def test_gate_fails_closed_on_regression_and_missing_metrics():
    regressed = _metrics(full_cli_import_ms=2500.0)
    result = evaluate_gate(regressed, _baseline())
    assert not result.ok
    assert any("full_cli_import_ms" in item for item in result.violations)

    missing = _metrics()
    del missing["default_prompt_tokens"]
    missing_result = evaluate_gate(missing, _baseline())
    assert not missing_result.ok
    assert any("default_prompt_tokens" in item for item in missing_result.violations)

    bad_baseline = evaluate_gate(regressed, {"version": 1})
    assert not bad_baseline.ok
    assert any("metrics missing" in item for item in bad_baseline.violations)


def test_gate_fails_when_default_tool_surface_grows():
    result = evaluate_gate(_metrics(default_tool_count=9), _baseline())
    assert not result.ok
    assert any("default_tool_count" in item for item in result.violations)


def test_checked_in_baseline_is_content_light_and_well_formed():
    payload = json.loads(DEFAULT_BASELINE.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert set(payload) == {"version", "metrics", "max_default_tools", "max_ratio"}
    assert set(payload["metrics"]) == {*LATENCY_KEYS, *RATIO_KEYS}
    for key, value in payload["metrics"].items():
        assert isinstance(value, (int, float)), key
        assert value > 0, key
    assert payload["max_default_tools"] == 8
    text = DEFAULT_BASELINE.read_text(encoding="utf-8")
    for forbidden in ("sys.path", "/Users/", "SYS"):
        assert forbidden not in text


def test_gate_fails_when_loaded_module_count_grows():
    result = evaluate_gate(_metrics(loaded_modules=1900), _baseline())
    assert not result.ok
    assert any("loaded_modules" in item for item in result.violations)
