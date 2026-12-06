"""Team tool profiles and capability pack selection."""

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
    base = {"profile": "team", "packs": (), "include": (), "exclude": ()}
    base.update(values)
    return ToolProfileSelection(**base)


def test_team_profile_keeps_its_default_tools():
    names = _selection().selected_names()
    assert names is not None
    assert len(names) == 16
    assert {"read_file", "write_file", "run_command", "find_refs",
            "memory_search", "load_skill", "skill"} <= names
    assert "browser_open" not in names
    assert "spawn_agent" not in names


def test_packs_include_and_exclude_are_composable():
    names = _selection(
        packs=("delegation", "web-browser"),
        exclude=("memory_search",),
        include=("code_impact",),
    ).selected_names()
    assert {"spawn_agent", "agent_read", "browser_open", "code_impact"} <= names
    assert "memory_search" not in names


def test_full_profile_returns_all_registered_names():
    names = configured_tool_names(
        SimpleNamespace(profile="full", packs=(), include=(), exclude=()),
        all_names=("read_file", "browser_open"),
    )
    assert names == frozenset({"read_file", "browser_open"})


def test_tools_settings_parse_profile_and_packs():
    settings = Settings.from_config({
        "tools": {
            "profile": "team-delegation",
            "packs": ["web-browser"],
            "include": ["code_impact"],
            "exclude": ["load_skill"],
        }
    })
    assert settings.tooling.profile == "team-delegation"
    assert settings.tooling.packs == ("web-browser",)
    assert settings.tooling.include == ("code_impact",)
    assert settings.tooling.exclude == ("load_skill",)
    assert "delegation" in PROFILE_PACKS["team-delegation"]
    assert "spawn_agent" in TOOL_PACKS["delegation"]
