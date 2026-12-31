"""Safe workspace_stats inventory: excludes hidden/internal state, reports scope."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.tool import ToolTier, ToolDescriptor
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.glob import WorkspaceStatsTool
from krelcode.scheduling.bootstrap.composition.tools import default_tools


def test_workspace_stats_excludes_krelcode_and_reports_breakdown(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / "project" / "nested").mkdir(parents=True)
    (workspace / "project" / "app.py").write_text("print('ok')", encoding="utf-8")
    (workspace / "project" / "nested" / "lib.py").write_text("x = 1", encoding="utf-8")
    (workspace / "project" / ".hidden_note").write_text("x", encoding="utf-8")
    (workspace / ".env").write_text("SECRET=1", encoding="utf-8")
    (workspace / ".krelcode" / "runs").mkdir(parents=True)
    for index in range(200):
        (workspace / ".krelcode" / "runs" / f"{index}.json").write_text(
            "{}", encoding="utf-8")
    (workspace / "root.txt").write_text("root", encoding="utf-8")
    ctx = ToolContext(workspace_root=workspace)
    result = asyncio.run(WorkspaceStatsTool().execute({}, ctx))
    assert not result.is_error
    stats = result.data["stats"]
    top = stats["top_level"]
    assert top["visible_entries"] == 2
    assert top["visible_files"] == 1
    assert top["visible_dirs"] == 1
    assert top["hidden_files"] == 1
    assert top["hidden_dirs"] == 1
    assert ".krelcode" in top["hidden_dir_names"]
    recursive = stats["recursive"]
    assert recursive["visible_files"] == 3
    assert recursive["hidden_files"] == 2
    assert stats["by_top_level"]["project"] == {
        "visible_files": 2,
        "hidden_files": 1,
        "visible_dirs": 1,
    }
    assert ".krelcode" in stats["excluded_top_level_dirs"]
    assert "excluded top-level dirs" in result.content
    assert "hidden/internal state is not scanned" in result.content
    assert ".krelcode" in result.content


def test_workspace_stats_is_exposed_as_core_readonly_tool():
    tool = next(t for t in default_tools() if t.name == "workspace_stats")
    descriptor = ToolDescriptor.from_tool(tool)
    assert descriptor.read_only is True
    assert descriptor.tier is ToolTier.CORE
    assert "not scanned" in WorkspaceStatsTool.prompt.lower() or (
        "excluding hidden/internal" in WorkspaceStatsTool.prompt.lower())
