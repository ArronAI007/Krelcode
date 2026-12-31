"""Built-in tool catalog composition."""

from __future__ import annotations

from typing import List, Optional

from krelcode.execution.browser.runtime import BrowserRuntime
from krelcode.contracts.tool import Tool
from krelcode.execution.lsp.manager import LSPManager
from krelcode.execution.lsp.tools import build_lsp_tools
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.media_memory import MediaMemoryService
from krelcode.state.session.memory_tool import MemorySearchTool
from krelcode.execution.tools.builtin.check_syntax import CheckSyntaxTool
from krelcode.execution.tools.builtin.database_migration import MigrationOptions, build_migration_tools
from krelcode.execution.tools.builtin.migration_action import MigrationActionTool
from krelcode.execution.tools.builtin.edit_file import EditFileTool
from krelcode.execution.tools.builtin.find_refs import FindRefsTool
from krelcode.execution.tools.builtin.glob import GlobTool, WorkspaceStatsTool
from krelcode.execution.tools.builtin.grep import GrepTool
from krelcode.execution.tools.builtin.job_tools import JobKillTool, JobOutputTool, JobStartTool
from krelcode.execution.tools.builtin.notebook import NotebookOptions, build_notebook_tools
from krelcode.execution.tools.builtin.read_file import ReadFileTool
from krelcode.execution.tools.builtin.repo_map import RepoMapTool
from krelcode.execution.tools.builtin.run_command import RunCommandTool
from krelcode.execution.tools.builtin.tool_search import ToolSearchTool
from krelcode.execution.tools.builtin.write_file import WriteFileTool
from krelcode.execution.tools.extension.ask_user import AskUserTool
from krelcode.execution.tools.extension.update_plan import UpdatePlanTool
from krelcode.execution.web.tools import WebRuntime


def default_tools(
    memory_store: Optional[MemoryStore] = None,
    *,
    lsp_manager: Optional[LSPManager] = None,
    web_runtime: Optional[WebRuntime] = None,
    browser_runtime: Optional[BrowserRuntime] = None,
    notebook_options: Optional[NotebookOptions] = None,
    migration_options: Optional[MigrationOptions] = None,
    media_memory: Optional[MediaMemoryService] = None,
    derived_view_runtime: Optional[object] = None,
) -> List[Tool]:
    """内置工具集（16 个；子代理工具在 build_loop 按需注册）。

    注意：这里只是 registry 的装配清单，不等于模型默认看到的工具。
    默认暴露面由 `tools/catalog_profiles.py` 的 `CORE_TOOLS` 决定（8 个），
    其余内置工具经 `tool_search` 按需发现。
    MCP 远程工具在运行时追加注册；Memory、Web、Browser、Notebook 与数据库
    迁移能力只在对应运行时/配置显式传入时装配，保持基础工具集向后兼容。"""
    tools: List[Tool] = [
        ReadFileTool(),
        WriteFileTool(),
        EditFileTool(),
        RunCommandTool(),
        GrepTool(),
        GlobTool(),
        WorkspaceStatsTool(),
        RepoMapTool(),
        FindRefsTool(),
        CheckSyntaxTool(),
        AskUserTool(),
        UpdatePlanTool(),
        JobStartTool(),
        JobOutputTool(),
        JobKillTool(),
        ToolSearchTool(),
    ]
    if memory_store is not None:
        tools.append(MemorySearchTool(memory_store))
    if lsp_manager is not None and lsp_manager.enabled:
        tools.extend(build_lsp_tools(lsp_manager))
    if web_runtime is not None and web_runtime.options.enabled:
        tools.extend(
            tool for tool in web_runtime.build_tools()
            if tool.name != "web_fetch"
        )
    if browser_runtime is not None and browser_runtime.options.enabled:
        from krelcode.execution.browser.tools import build_browser_tools

        tools.extend(
            tool for tool in build_browser_tools(browser_runtime)
            if tool.name != "browser_snapshot"
        )
    if notebook_options is not None and notebook_options.enabled:
        tools.extend(
            tool for tool in build_notebook_tools(notebook_options)
            if tool.name != "notebook_create"
        )
    if migration_options is not None and migration_options.enabled:
        tools.append(MigrationActionTool(migration_options))
        tools.extend(
            tool for tool in build_migration_tools(migration_options)
            if tool.name == "migration_create"
        )
    return tools
