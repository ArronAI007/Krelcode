"""glob：按模式匹配工作区内文件路径，新→旧排序（mtime）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, cast

from krelcode.contracts.tool import ToolContext, ToolTier
from krelcode.contracts.tool import ToolResult, TurnAbortSignal
from krelcode.core.fsutils import filter_pruned
from ..paths import (
    PathOutsideWorkspaceError, resolve_in_workspace, safe_file_in_workspace,
)
from krelcode.core.tool_prompt import ToolPromptExample
from krelcode.core.secret_guard import classify_secret_path
from ..workspace_files import workspace_tree_stats

MAX_RESULTS = 200


class GlobTool:
    read_only = True
    name = "glob"
    description = (
        "按 glob 模式匹配工作区内文件，返回相对路径，按修改时间新→旧排序。"
        "递归匹配用 '**'（如 '**/*.py'）；可用 path 限定起始子目录。"
        "自动跳过隐藏与依赖目录。"
    )
    prompt = """\
Use glob when the filename, extension, or directory pattern is uncertain and a
bounded path search is needed. Prefer a specific base path and pattern over a
whole-repository enumeration. Inspect the smallest useful result set, then read
the relevant files. Do not use glob as a content search; use grep for content.
"""
    when_to_use = (
        "The existence or location of files matching a path pattern is unknown.",
        "A task must enumerate a bounded class of files such as tests or migrations.",
    )
    when_not_to_use = (
        "The user named an exact file; read it directly.",
        "The task is to find content rather than paths; use grep.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Locate tests by filename pattern",
            input={"pattern": "tests/test_*.py", "path": "tests"},
            description=(
                "Resolve candidate paths with a bounded glob, then inspect only "
                "the files relevant to the task."
            ),
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "glob 模式，如 '**/*.py' 或 'tests/test_*.py'"},
            "path": {"type": "string", "description": "起始目录（相对工作区根，缺省全工作区）"},
        },
        "required": ["pattern"],
    }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern.strip():
            return ToolResult(content="pattern 必须是非空字符串", is_error=True)
        if Path(pattern).is_absolute():
            return ToolResult(content="pattern 必须是相对模式（搜索范围固定在工作区内）", is_error=True)

        try:
            base = resolve_in_workspace(ctx, str(args.get("path") or "."))
        except (PathOutsideWorkspaceError, ValueError) as e:
            return ToolResult(content=str(e), is_error=True)
        if not base.is_dir():
            return ToolResult(content=f"起始目录不存在: {base}", is_error=True)

        try:
            shown, total = await asyncio.to_thread(
                _scan_glob, base, pattern, ctx.workspace_root, ctx.abort)
        except (ValueError, OSError) as e:
            return ToolResult(content=f"非法 glob 模式: {e}", is_error=True)

        root = ctx.workspace_root.resolve()
        rels = [
            str(p.relative_to(root)) if p.is_relative_to(root) else str(p)
            for p in shown
        ]
        if not rels:
            return ToolResult(content=f"未找到匹配: {pattern!r}", data={"count": 0})
        note = f"\n[共 {total} 个匹配，仅显示最新 {MAX_RESULTS} 个]" if total > MAX_RESULTS else ""
        return ToolResult(content="\n".join(rels) + note, data={"count": total})


class WorkspaceStatsTool:
    """安全的工作区文件/目录统计，不扫描隐藏内部状态目录。"""

    read_only = True
    tool_tier = ToolTier.CORE
    name = "workspace_stats"
    description = (
        "统计工作区或子目录的条目数量：顶层可见/隐藏条目、递归可见/隐藏文件、目录数，"
        "并按顶层目录分解。自动跳过隐藏/依赖目录（包括 .krelcode 内部状态），"
        "不会像 shell find 那样扫描巨型运行时目录。"
    )
    prompt = """\
Use workspace_stats for counting files/directories or answering "how many files"
questions. It reports top-level visible/hidden entries and recursive counts while
excluding hidden/internal directories (including .krelcode workspace state).
State the scope explicitly in the final answer: current directory vs recursive,
visible vs hidden, and whether internal state was excluded. If the user asks for
a breakdown, call this once with the target path instead of running find over
the whole workspace.
"""
    when_to_use = (
        "The user asks how many files/directories exist or wants a directory breakdown.",
        "A bounded workspace inventory is needed without scanning internal state.",
    )
    when_not_to_use = (
        "The task needs file names or contents; use glob/grep/read_file.",
        "The user asks about a single exact file; inspect that file directly.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Count current workspace files safely",
            input={"path": "."},
            description=(
                "Report top-level and recursive visible/hidden counts with the "
                "exclusion note instead of scanning .krelcode."
            ),
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "相对工作区根目录；缺省 '.'",
            },
        },
    }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            base = resolve_in_workspace(ctx, str(args.get("path") or "."))
        except (PathOutsideWorkspaceError, ValueError) as exc:
            return ToolResult(content=str(exc), is_error=True)
        if not base.is_dir():
            return ToolResult(content=f"目录不存在: {base}", is_error=True)
        stats = await asyncio.to_thread(
            workspace_tree_stats,
            base=base,
            workspace_root=ctx.workspace_root,
            abort=ctx.abort,
        )
        top = stats["top_level"]
        recursive = stats["recursive"]
        assert isinstance(top, dict) and isinstance(recursive, dict)
        lines = [
            f"Workspace stats for {stats['relative_path']}:",
            (
                f"- top level: visible entries {top['visible_entries']} "
                f"({top['visible_files']} files, {top['visible_dirs']} dirs); "
                f"hidden entries {top['hidden_entries']} "
                f"({top['hidden_files']} files, {top['hidden_dirs']} dirs)"
            ),
            (
                f"- recursive (hidden/pruned dirs skipped): "
                f"visible files {recursive['visible_files']}, "
                f"hidden files {recursive['hidden_files']}, "
                f"visible dirs {recursive['visible_dirs']}"
            ),
        ]
        raw_hidden = top.get("hidden_dir_names")
        hidden_dirs = (
            [str(name) for name in raw_hidden]
            if isinstance(raw_hidden, list) else []
        )
        raw_excluded = stats.get("excluded_top_level_dirs")
        excluded = (
            [str(name) for name in raw_excluded]
            if isinstance(raw_excluded, list) else []
        )
        skipped = sorted({*hidden_dirs, *excluded})
        if skipped:
            lines.append(
                "- excluded top-level dirs: "
                + ", ".join(str(name) for name in skipped)
                + " (hidden/internal state is not scanned)"
            )
        by_top = stats.get("by_top_level")
        if isinstance(by_top, dict) and by_top:
            lines.append("- by top-level directory:")
            for name, bucket in sorted(by_top.items()):
                if not isinstance(bucket, dict):
                    continue
                lines.append(
                    f"  {name}: {bucket.get('visible_files', 0)} visible files, "
                    f"{bucket.get('hidden_files', 0)} hidden files, "
                    f"{bucket.get('visible_dirs', 0)} dirs"
                )
        return ToolResult(
            content="\n".join(lines),
            data={"stats": cast(Dict[str, Any], stats)},
        )


def _scan_glob(
    base: Path,
    pattern: str,
    workspace_root: Path,
    abort: TurnAbortSignal,
) -> tuple[List[Path], int]:
    abort.check()
    raw_matches = []
    for path in base.glob(pattern):
        abort.check()
        if path.is_file():
            raw_matches.append(path)
    matches: List[Path] = [
        path for path in filter_pruned(raw_matches, base)
        if safe_file_in_workspace(path, workspace_root)
        and classify_secret_path(path, workspace_root) is None
    ]

    def mtime(path: Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0

    matches.sort(key=mtime, reverse=True)
    return matches[:MAX_RESULTS], len(matches)
