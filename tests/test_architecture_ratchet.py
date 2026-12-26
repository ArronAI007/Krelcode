"""Architecture budget ratchet: limits may shrink, never grow."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest


ROOT = Path(__file__).parent.parent


def load_script() -> ModuleType:
    path = ROOT / "scripts" / "check_architecture_ratchet.py"
    spec = importlib.util.spec_from_file_location("architecture_ratchet", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ratchet = load_script()


def baseline(limits: dict[str, int], default: int = 800) -> dict:
    return {
        "file_size": {
            "max_unlisted_lines": default,
            "limits": limits,
        },
    }


def test_existing_limit_may_shrink_or_disappear():
    previous = baseline({"a.py": 1200, "b.py": 900})
    current = baseline({"a.py": 1000})
    assert ratchet.ratchet_violations(previous, current) == []


def test_existing_limit_cannot_increase():
    violations = ratchet.ratchet_violations(
        baseline({"a.py": 1200}),
        baseline({"a.py": 1201}),
    )
    assert violations == ["a.py 上限从 1200 提高到 1201"]


def test_default_limit_cannot_increase():
    violations = ratchet.ratchet_violations(
        baseline({}, default=800),
        baseline({}, default=1000),
    )
    assert violations == [
        "file_size.max_unlisted_lines 从 800 提高到 1000",
    ]


def test_new_listed_file_cannot_bypass_default_limit():
    violations = ratchet.ratchet_violations(
        baseline({}),
        baseline({"new.py": 801}),
    )
    assert violations == [
        "新基线文件 new.py 的上限 801 超过默认值 800",
    ]


def test_new_listed_file_within_default_is_allowed():
    assert ratchet.ratchet_violations(
        baseline({}),
        baseline({"new.py": 800}),
    ) == []


def test_invalid_toml_is_reported():
    with pytest.raises(ratchet.RatchetError, match="无法解析"):
        ratchet.load_baseline_bytes(b"[broken", "memory")


def test_pending_split_queue_is_tracked_in_docs():
    """拆分待办必须有持久载体：baseline 只留指针，docs 维护优先顺序。"""
    baseline_text = (ROOT / "architecture" / "baseline.toml").read_text(encoding="utf-8")
    assert "docs/architecture-maintenance.md" in baseline_text
    doc = (ROOT / "docs" / "architecture-maintenance.md").read_text(encoding="utf-8")
    assert "## 9.8 存量超限文件拆分待办" in doc
    for priority_file in (
        "src/krelcode/decision/agent/turn/entry/runtime.py",
        "src/krelcode/scheduling/runtime/execution/task_runtime.py",
    ):
        assert priority_file in doc, priority_file
        assert (ROOT / priority_file).exists(), priority_file


def test_reviewed_rename_keeps_its_budget() -> None:
    """纯移动的文件继承原预算；未登记的"新超限文件"仍然被拒。"""
    ratchet_violations = load_script().ratchet_violations
    previous = {"file_size": {"max_unlisted_lines": 800,
                              "limits": {"agent/turn/loop.py": 803}}}
    renamed = {"file_size": {
        "max_unlisted_lines": 800,
        "renames": {"agent/turn/entry/loop.py": "agent/turn/loop.py"},
        "limits": {"agent/turn/entry/loop.py": 803},
    }}
    assert ratchet_violations(previous, renamed) == []

    unregistered = {"file_size": {
        "max_unlisted_lines": 800,
        "limits": {"agent/turn/entry/loop.py": 803},
    }}
    violations = ratchet_violations(previous, unregistered)
    assert violations and "新基线文件" in violations[0]


def test_rename_cannot_raise_the_budget() -> None:
    ratchet_violations = load_script().ratchet_violations
    previous = {"file_size": {"max_unlisted_lines": 800,
                              "limits": {"old.py": 900}}}
    current = {"file_size": {
        "max_unlisted_lines": 800,
        "renames": {"new.py": "old.py"},
        "limits": {"new.py": 950},
    }}
    violations = ratchet_violations(previous, current)
    assert violations and "提高到" in violations[0]


def test_stale_rename_entry_does_not_create_a_false_violation() -> None:
    """重命名已落到基线后，残留的 renames 条目不应把文件当成新增超限。"""
    ratchet_violations = load_script().ratchet_violations
    previous = {"file_size": {
        "max_unlisted_lines": 800,
        "limits": {"agent/turn/entry/loop.py": 803},
    }}
    current = {"file_size": {
        "max_unlisted_lines": 800,
        "renames": {"agent/turn/entry/loop.py": "agent/turn/loop.py"},
        "limits": {"agent/turn/entry/loop.py": 803},
    }}
    assert ratchet_violations(previous, current) == []


def test_complexity_budget_cannot_increase():
    previous = {"complexity": {
        "modules": 1000, "packages": 60, "contract_modules": 150}}
    current = {"complexity": {
        "modules": 1001, "packages": 60, "contract_modules": 150}}
    assert ratchet.complexity_violations(previous, current) == [
        "complexity.modules 从 1000 提高到 1001"]


def test_complexity_budget_may_shrink_or_disappear():
    previous = {"complexity": {
        "modules": 1000, "packages": 60, "contract_modules": 150}}
    current = {"complexity": {
        "modules": 950, "packages": 59, "contract_modules": 140}}
    assert ratchet.complexity_violations(previous, current) == []
    assert ratchet.complexity_violations(previous, {}) == []


def test_ratchet_violations_includes_complexity_growth():
    previous = {"complexity": {"modules": 100, "packages": 5, "contract_modules": 10}}
    current = {"complexity": {"modules": 101, "packages": 5, "contract_modules": 10}}
    violations = ratchet.ratchet_violations(previous, current)
    assert any("complexity.modules" in item for item in violations)


def test_checked_in_baseline_declares_complexity_ratchet():
    baseline_text = (ROOT / "architecture" / "baseline.toml").read_text(encoding="utf-8")
    assert "[complexity]" in baseline_text
    for key in ("modules =", "packages =", "contract_modules ="):
        assert key in baseline_text, key


def test_pillar_edge_budget_cannot_increase():
    previous = {"pillar_edges": {
        "agent_tools_imports": 24, "agent_safety_imports": 24}}
    current = {"pillar_edges": {
        "agent_tools_imports": 25, "agent_safety_imports": 24}}
    assert ratchet.pillar_edge_violations(previous, current) == [
        "pillar_edges.agent_tools_imports 从 24 提高到 25"]


def test_pillar_edge_budget_may_shrink():
    previous = {"pillar_edges": {
        "agent_tools_imports": 24, "agent_safety_imports": 24}}
    current = {"pillar_edges": {
        "agent_tools_imports": 20, "agent_safety_imports": 18}}
    assert ratchet.pillar_edge_violations(previous, current) == []


def test_ratchet_violations_includes_pillar_edges():
    previous = {"pillar_edges": {"agent_tools_imports": 24}}
    current = {"pillar_edges": {"agent_tools_imports": 30}}
    violations = ratchet.ratchet_violations(previous, current)
    assert any("pillar_edges.agent_tools_imports" in item for item in violations)
