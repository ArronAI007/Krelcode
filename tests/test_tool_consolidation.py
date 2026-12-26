"""Consolidated action tools dispatch to their family implementations."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.skills.action_tools import SkillTool
from krelcode.scheduling.subagent.action_tools import AgentReadTool
from krelcode.execution.tools.builtin.database_migration import MigrationOptions
from krelcode.execution.tools.builtin.migration_action import MigrationActionTool
from krelcode.execution.tools.builtin.job_tools import JobOutputTool
from krelcode.execution.tools.builtin.notebook import NotebookEditTool, NotebookOptions


def run(coro):
    return asyncio.run(coro)


def _ctx(tmp_path: Path, **kwargs) -> ToolContext:
    return ToolContext(workspace_root=tmp_path, sandbox_enabled=False, **kwargs)


def test_job_output_action_list_dispatches_to_job_list(tmp_path):
    class Jobs:
        def list_jobs(self):
            return []

    result = run(JobOutputTool().execute(
        {"action": "list"}, _ctx(tmp_path, shell_jobs=Jobs())))
    assert not result.is_error
    assert "当前没有后台任务" in result.content


def test_notebook_edit_action_create_dispatches_to_create(tmp_path):
    result = run(NotebookEditTool(NotebookOptions()).execute({
        "action": "create",
        "path": "new.ipynb",
        "cells": [{"cell_type": "markdown", "source": "# New"}],
    }, _ctx(tmp_path)))
    assert not result.is_error
    assert (tmp_path / "new.ipynb").is_file()


def test_migration_inspect_action_validate_dispatches(tmp_path):
    result = run(MigrationActionTool(MigrationOptions()).execute(
        {"action": "validate", "path": "."}, _ctx(tmp_path)))
    assert not result.is_error
    assert "<migration_validate" in result.content


def test_agent_read_action_list_dispatches(tmp_path):
    class Manager:
        def status_lines(self):
            return []

    result = run(AgentReadTool(Manager()).execute(
        {"action": "list"}, _ctx(tmp_path)))
    assert not result.is_error
    assert "暂无子代理" in result.content


def test_skill_action_list_dispatches(tmp_path):
    class Manager:
        def list(self, query="", model_invocable_only=True):
            return []

    result = run(SkillTool(Manager()).execute(
        {"action": "list"}, _ctx(tmp_path)))
    assert not result.is_error
    assert "没有匹配" in result.content


def test_default_tools_use_consolidated_feature_families(tmp_path):
    from krelcode.scheduling.bootstrap.composition.tools import default_tools
    from krelcode.execution.browser.runtime import BrowserOptions, BrowserRuntime
    from krelcode.execution.tools.builtin.database_migration import MigrationOptions
    from krelcode.execution.tools.builtin.notebook import NotebookOptions

    browser = BrowserRuntime.from_options(BrowserOptions())
    names = {
        tool.name for tool in default_tools(
            browser_runtime=browser,
            notebook_options=NotebookOptions(),
            migration_options=MigrationOptions(),
        )
    }
    assert {
        "job_start", "job_output", "job_kill",
        "browser_open", "browser_close",
        "notebook_inspect", "notebook_edit",
        "migration_inspect", "migration_create",
    } <= names
    assert not {
        "job_list", "notebook_create", "migration_validate",
        "browser_snapshot", "code_execute",
    } & names
