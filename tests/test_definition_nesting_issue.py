"""装配期嵌套校验（US2，SC-003）。

子代理最多一层：定义里声明派生工具时，加载期就应给出可见 issue 并跳过该定义，
而不是等到 spawn 才失败。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.scheduling.subagent.definition import AgentDefinitionManager
from krelcode.scheduling.subagent.limits import SubagentNestingRejected


def _write_definition(path: Path, *, tools: str, name: str) -> None:
    path.write_text(
        "---\n"
        f"name: {name}\n"
        "description: 测试用定义\n"
        f"tools: {tools}\n"
        "---\n"
        "你是测试用子代理。\n",
        encoding="utf-8",
    )


def test_definition_with_spawn_tool_reports_issue(tmp_path: Path) -> None:
    root = tmp_path / "agents"
    root.mkdir()
    (tmp_path / "home").mkdir(exist_ok=True)
    _write_definition(root / "nested.md", tools="read_file,spawn_agent", name="nested")
    loader = AgentDefinitionManager(
        tmp_path, home=tmp_path / "home", extra_paths=["agents"])

    issues = loader.issues

    assert issues, "含派生工具的定义必须产生可见 issue"
    assert "nested.md" in issues[0].path.name
    assert "最多一层" in issues[0].message


def test_rejected_definition_is_not_selectable(tmp_path: Path) -> None:
    root = tmp_path / "agents"
    root.mkdir()
    (tmp_path / "home").mkdir(exist_ok=True)
    _write_definition(root / "nested.md", tools="spawn_agent", name="nested")
    loader = AgentDefinitionManager(
        tmp_path, home=tmp_path / "home", extra_paths=["agents"])

    with pytest.raises(KeyError):
        loader.get("nested")


def test_other_definitions_still_load(tmp_path: Path) -> None:
    root = tmp_path / "agents"
    root.mkdir()
    (tmp_path / "home").mkdir(exist_ok=True)
    _write_definition(root / "nested.md", tools="spawn_agent", name="nested")
    _write_definition(root / "fine.md", tools="read_file,bash", name="fine")
    loader = AgentDefinitionManager(
        tmp_path, home=tmp_path / "home", extra_paths=["agents"])

    assert loader.get("fine").name == "fine"
    assert len(loader.issues) == 1, "不得因一个定义有问题而整目录失败"


def test_no_false_positive(tmp_path: Path) -> None:
    root = tmp_path / "agents"
    root.mkdir()
    (tmp_path / "home").mkdir(exist_ok=True)
    _write_definition(root / "fine.md", tools="read_file,spawn_like_helper", name="fine")
    loader = AgentDefinitionManager(
        tmp_path, home=tmp_path / "home", extra_paths=["agents"])

    assert loader.issues == ()
    assert loader.get("fine").name == "fine"


def test_message_explains_alternative(tmp_path: Path) -> None:
    root = tmp_path / "agents"
    root.mkdir()
    (tmp_path / "home").mkdir(exist_ok=True)
    _write_definition(root / "nested.md", tools="spawn_agent", name="nested")
    loader = AgentDefinitionManager(
        tmp_path, home=tmp_path / "home", extra_paths=["agents"])

    message = loader.issues[0].message
    assert "父任务直接派生" in message, "报错必须给出替代做法"


def test_builtin_definitions_pass_same_validation() -> None:
    """T024：内置定义走同一校验（内置由代码维护，命中即缺陷）。"""
    from krelcode.scheduling.subagent.definition import builtin_agent_definitions
    from krelcode.scheduling.subagent.limits import assert_no_nesting

    definitions = builtin_agent_definitions()
    assert definitions
    for definition in definitions:
        assert_no_nesting(definition.name, definition.allowed_tools)


def test_spawn_still_rejects_at_runtime() -> None:
    """派生期兜底不受装配期校验影响（手工注入仍被拒）。"""
    from krelcode.scheduling.subagent.limits import assert_no_nesting

    with pytest.raises(SubagentNestingRejected):
        assert_no_nesting("nested", ("spawn_agent",))
