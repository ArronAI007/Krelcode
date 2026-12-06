"""Local tool profiles and capability packs.

The registry may know many capabilities; a profile decides which ones are
allowed to reach the model by default. Unknown/dynamic MCP and plugin tools are
left untouched because their ownership is external to these built-in packs.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Iterable, Optional

CORE_TOOLS: frozenset[str] = frozenset({
    "ask_user", "edit_file", "get_time", "glob", "grep",
    "read_file", "run_command", "tool_search", "update_plan", "write_file",
})

TOOL_PACKS: dict[str, frozenset[str]] = {
    "code-intelligence": frozenset({
        "code_impact", "find_refs", "repo_map", "check_syntax",
    }),
    "memory-assets": frozenset({
        "memory_search", "media_memory_ingest", "asset_catalog",
    }),
    "delegation": frozenset({
        "spawn_agent", "agent_read", "agent_control",
    }),
    "skills": frozenset({
        "load_skill", "skill", "run_skill_script",
    }),
    "web-browser": frozenset({
        "web_fetch", "web_search", "browser_open", "browser_close",
    }),
    "notebook": frozenset({"notebook_inspect", "notebook_edit"}),
    "database": frozenset({"migration_inspect", "migration_create"}),
    "jobs": frozenset({"job_start", "job_output", "job_kill"}),
}

_TEAM_EXTRAS = frozenset({
    "find_refs", "repo_map", "check_syntax", "memory_search",
    # The read-only `skill` surface is part of the normal team workflow:
    # resource lookup must work without an extra tool_search hop.  Bundled
    # run_skill_script remains discoverable because it is mutating/high-risk.
    "load_skill", "skill",
})

PROFILE_PACKS: dict[str, tuple[str, ...]] = {
    "minimal": (),
    "team": (),
    "team-delegation": ("delegation", "skills"),
    "team-research": ("web-browser",),
    "team-data": ("notebook", "database"),
    "team-ops": ("jobs", "memory-assets"),
    "full": tuple(TOOL_PACKS),
}


@dataclass(frozen=True)
class ToolProfileSelection:
    profile: str
    packs: tuple[str, ...]
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    allowlist: tuple[str, ...] = ()
    denylist: tuple[str, ...] = ()

    def selected_names(self) -> Optional[frozenset[str]]:
        """Return ``None`` when the full catalogue is allowed."""
        if self.profile == "full":
            return None
        selected = set(CORE_TOOLS)
        if self.profile != "minimal":
            selected.update(_TEAM_EXTRAS)
        for pack in (*PROFILE_PACKS.get(self.profile, ()), *self.packs):
            selected.update(TOOL_PACKS.get(pack, ()))
        selected.update(self.include)
        selected.difference_update(self.exclude)
        if self.allowlist:
            selected = {
                name for name in selected
                if any(fnmatchcase(name, pat) for pat in self.allowlist)
            }
        selected = {
            name for name in selected
            if not any(fnmatchcase(name, pat) for pat in self.denylist)
        }
        return frozenset(selected)


def profile_selection(settings: object) -> ToolProfileSelection:
    return ToolProfileSelection(
        profile=str(getattr(settings, "profile", "team") or "team"),
        packs=tuple(getattr(settings, "packs", ()) or ()),
        include=tuple(getattr(settings, "include", ()) or ()),
        exclude=tuple(getattr(settings, "exclude", ()) or ()),
        allowlist=tuple(getattr(settings, "allowlist", ()) or ()),
        denylist=tuple(getattr(settings, "denylist", ()) or ()),
    )


def configured_tool_names(
    settings: object,
    *,
    all_names: Iterable[str] = (),
) -> Optional[frozenset[str]]:
    """Return names to preload; ``None`` means no profile (core only)."""
    selection = profile_selection(settings)
    if selection.profile == "full":
        names = set(all_names)
        if selection.allowlist:
            names = {
                name for name in names
                if any(fnmatchcase(name, pat) for pat in selection.allowlist)
            }
        return frozenset(
            name for name in names
            if not any(fnmatchcase(name, pat) for pat in selection.denylist)
        )
    return selection.selected_names()


def apply_catalog_policy(registry: object, settings: object) -> None:
    """Hard team allow/deny policy; unlike a profile this removes the tool."""
    allowlist = tuple(getattr(settings, "allowlist", ()) or ())
    denylist = tuple(getattr(settings, "denylist", ()) or ())
    if not allowlist and not denylist:
        return
    for name in tuple(getattr(registry, "names")()):
        allowed = not allowlist or any(
            fnmatchcase(name, pattern) for pattern in allowlist)
        denied = any(fnmatchcase(name, pattern) for pattern in denylist)
        if denied or not allowed:
            getattr(registry, "unregister")(name)


__all__ = [
    "CORE_TOOLS",
    "PROFILE_PACKS",
    "TOOL_PACKS",
    "ToolProfileSelection",
    "apply_catalog_policy",
    "configured_tool_names",
    "profile_selection",
]
