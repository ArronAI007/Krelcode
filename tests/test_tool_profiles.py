"""Local tool profiles and capability pack selection."""

from __future__ import annotations

from types import SimpleNamespace

from krelcode.core.settings import Settings
from krelcode.tools.catalog_profiles import (
    PROFILE_PACKS,
    TOOL_PACKS,
    ToolProfileSelection,
    configured_tool_names,
)


def _selection(**values):
    base = {"profile": "standard", "packs": (), "include": (), "exclude": ()}
    base.update(values)
    return ToolProfileSelection(**base)


def test_standard_profile_keeps_its_default_tools():
    names = _selection().selected_names()
    assert names is not None
    # 默认预加载面收敛为 8 个 CORE_TOOLS（对齐 Claude Code 的精简默认面）。
    assert len(names) == 8
    assert names == frozenset({
        "ask_user", "edit_file", "grep", "read_file",
        "run_command", "tool_search", "update_plan", "write_file",
    })
    assert "browser_open" not in names
    assert "spawn_agent" not in names


def test_discoverable_readonly_tools_are_not_preloaded():
    """可被 run_command 覆盖的封装型只读工具进 pack，默认靠 tool_search 发现。"""
    names = _selection().selected_names()
    assert names is not None
    for name in ("glob", "repo_map", "find_refs", "check_syntax"):
        assert name not in names
        assert name in TOOL_PACKS["code-intelligence"]

    with_pack = _selection(packs=("code-intelligence",)).selected_names()
    assert with_pack is not None
    assert {"glob", "repo_map", "find_refs", "check_syntax"} <= with_pack


def test_packs_include_and_exclude_are_composable():
    names = _selection(
        packs=("delegation", "web-browser"),
        exclude=("memory_search",),
        include=("code_impact",),
    ).selected_names()
    assert {"spawn_agent", "agent_read", "browser_open", "code_impact"} <= names
    assert "memory_search" not in names

    with_packs = _selection(packs=("memory-assets", "skills")).selected_names()
    assert with_packs is not None
    assert {"memory_search", "load_skill", "skill"} <= with_packs


def test_full_profile_returns_all_registered_names():
    names = configured_tool_names(
        SimpleNamespace(profile="full", packs=(), include=(), exclude=()),
        all_names=("read_file", "browser_open"),
    )
    assert names == frozenset({"read_file", "browser_open"})


def test_tools_settings_parse_profile_and_packs():
    settings = Settings.from_config({
        "tools": {
            "profile": "delegation",
            "packs": ["web-browser"],
            "include": ["code_impact"],
            "exclude": ["load_skill"],
        }
    })
    assert settings.tooling.profile == "delegation"
    assert settings.tooling.packs == ("web-browser",)
    assert settings.tooling.include == ("code_impact",)
    assert settings.tooling.exclude == ("load_skill",)
    assert "delegation" in PROFILE_PACKS["delegation"]
    assert "spawn_agent" in TOOL_PACKS["delegation"]
