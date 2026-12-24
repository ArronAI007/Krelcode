"""Typed configuration settings: coercion, defaults and tolerated issues."""

from __future__ import annotations

from pathlib import Path

import pytest

from krelcode.config import load_config_layers
from krelcode.core.settings import (
    ContextSettings,
    MemorySettings,
    RuntimeSettings,
    Settings,
    SettingsIssue,
)


def test_empty_config_yields_documented_defaults() -> None:
    settings = Settings.from_config({})

    assert settings.clean
    assert settings.context == ContextSettings()
    assert settings.memory == MemorySettings()
    assert settings.runtime == RuntimeSettings()
    assert settings.runtime.max_concurrency == 2
    assert settings.runtime.max_queue_size == 100
    assert settings.sandbox.backend == "auto"
    assert settings.environment.backend == "local"
    assert settings.environment.strict_contract is True
    assert settings.plugins.enforce_dependencies is True
    assert settings.skills.enabled is True
    assert settings.memory.bm25_enabled is True
    assert settings.ui.show_thinking is False

    expanded = Settings.from_config({"ui": {"show_thinking": True}})
    assert expanded.ui.show_thinking is True


def test_sections_are_coerced_from_strings() -> None:
    settings = Settings.from_config({
        "context": {
            "recent_window_messages": "12",
            "background_compact": "yes",
            "background_compact_ratio": "0.5",
        },
        "runtime": {"max_concurrency": "4", "retry_attempts": 3},
        "sandbox": {"network": "no", "backend": "bubblewrap"},
        "environment": {"prewarm_pools": [{"id": "a"}, "not-a-table"]},
    })

    assert settings.context.recent_window_messages == 12
    assert settings.context.background_compact is True
    assert settings.context.background_compact_ratio == 0.5
    assert settings.runtime.max_concurrency == 4
    assert settings.runtime.retry_attempts == 3
    assert settings.sandbox.network is False
    assert settings.sandbox.backend == "bubblewrap"
    assert settings.environment.prewarm_pools == ({"id": "a"},)


def test_malformed_values_fall_back_and_are_reported() -> None:
    settings = Settings.from_config({
        "runtime": {"max_concurrency": {"nested": 1}, "retry_attempts": None},
        "sandbox": {"backend": 7},
    })

    assert settings.runtime.max_concurrency == 2
    assert settings.runtime.retry_attempts == 1
    assert settings.sandbox.backend == "auto"
    assert not settings.clean

    issues = {issue.key: issue for issue in settings.issues}
    assert issues["max_concurrency"].section == "runtime"
    assert issues["max_concurrency"].expected == "int"
    assert issues["max_concurrency"].actual_type == "dict"
    assert "runtime" in issues["max_concurrency"].as_text()
    assert isinstance(issues["backend"], SettingsIssue)


def test_scalar_section_is_reported_instead_of_crashing() -> None:
    settings = Settings.from_config({"memory": "not-a-table"})

    assert settings.memory.mode == "off"
    assert any(issue.section == "memory" for issue in settings.issues)


def test_numeric_bounds_are_enforced() -> None:
    settings = Settings.from_config({
        "runtime": {"max_concurrency": 0, "max_queue_size": -5},
        "environment": {"pool_idle_ttl_seconds": 0.1},
    })

    assert settings.runtime.max_concurrency == 1
    assert settings.runtime.max_queue_size == 0
    assert settings.environment.pool_idle_ttl_seconds == pytest.approx(1.0)


def test_raw_mapping_stays_available_for_unmigrated_consumers() -> None:
    raw = {"context": {"recent_window_messages": 3}, "custom": {"x": 1}}
    settings = Settings.from_config(raw)

    assert settings.section("custom") == {"x": 1}
    assert settings.section("missing") == {}
    assert settings.raw["context"]["recent_window_messages"] == 3


def test_tooling_flags_track_optional_tier_sections() -> None:
    settings = Settings.from_config({
        "browser": {"enabled": True},
        "notebook": {"enabled": "true"},
        "database": {"enabled": False},
    })

    assert settings.tooling.browser_enabled is True
    assert settings.tooling.notebook_enabled is True
    assert settings.tooling.database_enabled is False
    assert settings.tooling.lsp_enabled is False


def test_settings_are_frozen() -> None:
    settings = Settings.from_config({})

    with pytest.raises(Exception):
        settings.runtime.max_concurrency = 10  # type: ignore[misc]


def test_layered_loader_result_feeds_settings(tmp_path: Path) -> None:
    project = tmp_path / "krelcode.toml"
    project.write_text(
        "[runtime]\nmax_concurrency = 6\n\n[sandbox]\nnetwork = true\n",
        encoding="utf-8",
    )
    bundle = load_config_layers(workspace=tmp_path)
    settings = Settings.from_config(bundle.data)

    assert settings.runtime.max_concurrency == 6
    assert settings.sandbox.network is True
    assert settings.clean


# -- durability_profile：写放大旋钮 ------------------------------------------------------------
#
# 每个任务状态转换都会原子落盘（tmp + fsync + rename + dir fsync）。实测一个两步 turn 有
# 62 次状态提交、145 次原子写；ephemeral 能省掉约 1/3（但崩溃即丢任务）。默认 balanced，
# 非法取值容忍退回到 balanced 并记录 issue。

def test_durability_profile_defaults_to_balanced() -> None:
    from krelcode.core.settings import RuntimeSettings

    settings = RuntimeSettings.from_config({}, [])
    assert settings.durability_profile == "balanced"


def test_durability_profile_accepts_known_values() -> None:
    from krelcode.core.settings import RuntimeSettings

    for value in ("strict", "balanced", "ephemeral"):
        settings = RuntimeSettings.from_config(
            {"durability_profile": value}, [])
        assert settings.durability_profile == value


def test_unknown_durability_profile_is_tolerated() -> None:
    from krelcode.core.settings import RuntimeSettings

    issues: list = []
    settings = RuntimeSettings.from_config(
        {"durability_profile": "very-fast"}, issues)

    assert settings.durability_profile == "balanced"
    assert any(issue.key == "durability_profile" for issue in issues)


def test_orchestration_concurrency_defaults_to_derived() -> None:
    """契约变更：键缺失 = 让调用方推导（max_concurrency+2），0 才是"显式不设上限"。"""
    from krelcode.core.settings import RuntimeSettings

    settings = RuntimeSettings.from_config({}, [])

    assert settings.max_orchestration_concurrency is None


def test_orchestration_concurrency_is_read_and_floored() -> None:
    from krelcode.core.settings import RuntimeSettings

    assert RuntimeSettings.from_config(
        {"max_orchestration_concurrency": 6}, []
    ).max_orchestration_concurrency == 6
    issues: list = []
    negative = RuntimeSettings.from_config(
        {"max_orchestration_concurrency": -3}, issues)
    assert negative.max_orchestration_concurrency is None, (
        "负值属于配置问题：回落到推导并记录 issue")
    assert any(issue.key == "max_orchestration_concurrency" for issue in issues)
    assert RuntimeSettings.from_config(
        {"max_orchestration_concurrency": 0}, []
    ).max_orchestration_concurrency == 0, "显式 0 = 不设上限"


def test_subagent_slots_are_configurable() -> None:
    """T023：子代理类上限必须来自配置，不能是硬编码 8。"""
    from krelcode.core.settings import RuntimeSettings

    assert RuntimeSettings.from_config({}, []).max_subagents == 8
    assert RuntimeSettings.from_config(
        {"max_subagents": 3}, []).max_subagents == 3
    assert RuntimeSettings.from_config(
        {"max_subagents": -2}, []).max_subagents == 0


def test_context_model_overrides_resolve_by_specificity() -> None:
    settings = Settings.from_config({
        "context": {
            "recent_window_messages": 10,
            "recent_window_tokens": 4000,
            "model_overrides": {
                "*": {"recent_window_tokens": 2000},
                "openai/*": {"recent_window_messages": 4},
                "openai/gpt-4o": {"max_tokens": 32000},
            },
        },
    })

    base = settings.context.for_model("anthropic", "claude")
    assert base.recent_window_tokens == 2000
    assert base.recent_window_messages == 0

    provider = settings.context.for_model("openai", "gpt-4o-mini")
    assert provider.recent_window_messages == 4
    assert provider.recent_window_tokens == 2000

    exact = settings.context.for_model("openai", "gpt-4o")
    assert exact.recent_window_messages == 4
    assert exact.recent_window_tokens == 2000
    assert exact.max_tokens == 32000


# -- 一次性运行默认 ephemeral（durability_profile 按运行模式解析） ----------------------------

def test_one_shot_run_defaults_to_ephemeral_durability() -> None:
    from types import SimpleNamespace

    from krelcode.bootstrap.application_stages.context import (
        _apply_runtime_durability,
    )
    from krelcode.contracts.tool import RunMode

    settings = Settings.from_config({})
    args = SimpleNamespace()
    resolved = _apply_runtime_durability(
        args, {}, settings, RunMode.PRINT)
    assert resolved.runtime.durability_profile == "ephemeral"
    assert settings.runtime.durability_profile == "balanced"

    repl = _apply_runtime_durability(args, {}, settings, RunMode.REPL)
    assert repl.runtime.durability_profile == "balanced"


def test_explicit_durability_config_and_cli_override_mode_default() -> None:
    from types import SimpleNamespace

    from krelcode.bootstrap.application_stages.context import (
        _apply_runtime_durability,
    )
    from krelcode.contracts.tool import RunMode

    explicit = Settings.from_config(
        {"runtime": {"durability_profile": "balanced"}})
    configured = _apply_runtime_durability(
        SimpleNamespace(), {"runtime": {"durability_profile": "balanced"}},
        explicit, RunMode.PRINT)
    assert configured.runtime.durability_profile == "balanced"

    cli = _apply_runtime_durability(
        SimpleNamespace(runtime_durability="strict"), {}, explicit, RunMode.REPL)
    assert cli.runtime.durability_profile == "strict"


def test_parser_accepts_runtime_durability_flag() -> None:
    from krelcode.bootstrap.parser import build_parser

    parser = build_parser()
    args = parser.parse_args(["--runtime-durability", "ephemeral"])
    assert args.runtime_durability == "ephemeral"
    assert parser.parse_args([]).runtime_durability is None


def test_progress_thresholds_are_configurable() -> None:
    defaults = Settings.from_config({}).runtime
    assert defaults.progress_window == 8
    assert defaults.progress_repeated_error_threshold == 3
    assert defaults.progress_no_fact_threshold == 4
    assert defaults.progress_stagnant_plan_threshold == 4
    assert defaults.progress_max_replans is None

    configured = Settings.from_config({
        "runtime": {
            "progress_window": 4,
            "progress_repeated_error_threshold": 5,
            "progress_no_fact_threshold": 2,
            "progress_stagnant_plan_threshold": 3,
            "progress_max_replans": 2,
        }
    }).runtime
    assert configured.progress_window == 4
    assert configured.progress_repeated_error_threshold == 5
    assert configured.progress_no_fact_threshold == 2
    assert configured.progress_stagnant_plan_threshold == 3
    assert configured.progress_max_replans == 2
