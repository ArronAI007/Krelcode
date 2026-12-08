"""编排上限解析与优先级（Wave A/B / US3，见 quickstart.md §2）。

守护"上限只有一个可解释的旋钮"：默认推导、显式 0 关闭、负值是配置问题，
且 OrchestrationLimitView 不允许用 0 表达"不设上限"。
"""

from __future__ import annotations

import pytest

from krelcode.contracts.orchestration_limit import (
    LimitSource,
    OrchestrationLimitView,
)
from krelcode.core.settings import Settings
from krelcode.subagent.limits import (
    SubagentNestingRejected,
    assert_no_nesting,
    resolve_total,
)


def test_default_total_is_max_concurrency_plus_two() -> None:
    resolution = resolve_total(None, 2)
    assert resolution.total == 4
    assert resolution.source is LimitSource.DERIVED
    assert "max_concurrency+2" in resolution.basis
    assert resolution.issue == ""


def test_explicit_zero_means_disabled() -> None:
    resolution = resolve_total(0, 2)
    assert resolution.total is None
    assert resolution.source is LimitSource.DISABLED
    assert resolution.disabled is True


def test_negative_is_config_issue_and_falls_back_to_derived() -> None:
    resolution = resolve_total(-3, 2)
    assert resolution.total == 4
    assert resolution.source is LimitSource.DERIVED
    assert "不能为负" in resolution.issue


def test_positive_value_is_configured() -> None:
    resolution = resolve_total(9, 2)
    assert resolution.total == 9
    assert resolution.source is LimitSource.CONFIGURED


def test_settings_distinguishes_absent_from_explicit_zero() -> None:
    absent = Settings.from_config({}).runtime.max_orchestration_concurrency
    explicit_zero = Settings.from_config(
        {"runtime": {"max_orchestration_concurrency": 0}}
    ).runtime.max_orchestration_concurrency
    assert absent is None, "键缺失必须是 None（推导），不能与显式 0 混为一谈"
    assert explicit_zero == 0


def test_disabled_must_be_marked_in_view() -> None:
    with pytest.raises(ValueError, match="disabled"):
        OrchestrationLimitView(total=None, source=LimitSource.DERIVED)
    with pytest.raises(ValueError, match="disabled"):
        OrchestrationLimitView(total=4, source=LimitSource.DISABLED)


def test_view_reports_saturation() -> None:
    view = OrchestrationLimitView(
        total=4, active_tasks=1, active_subagents=3, queued=2)
    assert view.active_total == 4
    assert view.saturated is True
    payload = view.as_dict()
    assert payload["total"] == 4
    assert payload["source"] == "derived"
    disabled = OrchestrationLimitView(source=LimitSource.DISABLED)
    assert disabled.saturated is False
    assert disabled.as_dict()["total"] is None


def test_nesting_is_rejected_with_actionable_message() -> None:
    with pytest.raises(SubagentNestingRejected, match="最多一层"):
        assert_no_nesting("researcher", ["read_file", "spawn_agent"])
    # 不含派生工具时通过
    assert_no_nesting("researcher", ["read_file", "bash"])
    assert_no_nesting("researcher", None)
