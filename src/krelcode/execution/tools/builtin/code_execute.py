"""Structured task-workspace code execution with persisted scripts and logs."""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path
from typing import Any, Dict

from krelcode.contracts.tool import ToolContext, ToolExecutionRuntime, ToolResult, ToolTier
from krelcode.contracts.environment_models import EnvironmentKind
from krelcode.core.secret_guard import classify_secret_path
from krelcode.core.fsutils import FileChangedError, UnsafeFileError
from ..paths import (
    PathOutsideWorkspaceError,
    atomic_write_text,
    resolve_in_workspace,
)
from krelcode.core.tool_prompt import ToolPromptExample
from .run_command import MAX_TIMEOUT, RunCommandTool

MAX_CODE_CHARS = 200_000
MAX_ARGUMENTS = 100


class CodeExecuteTool:
    name = "code_execute"
    tool_tier = ToolTier.DISCOVERABLE
    execution_runtime = ToolExecutionRuntime.SANDBOX
    description = (
        "把脚本写入任务工作区的 scripts/，在 Sandbox 中执行，并把输出保存到 "
        "logs/。适合数据分析、文件转换和需要多步迭代的程序化任务。"
    )
    prompt = """\
Use code_execute when a task needs a reproducible program rather than a sequence
of ad hoc shell snippets. The tool persists the exact script and execution log in
the task workspace, so use a descriptive filename and make the script read
declared inputs and write outputs to explicit workspace paths.

The action is still executed through Sandbox and approval controls. Never assume
success from process exit alone: inspect generated artifacts, validate schemas or
statistics, and compare them with the user's acceptance criteria. Do not place
credentials in source code; use the Environment Secret Broker when a capability
needs delegated credentials.
"""
    when_to_use = (
        "A data/file task needs iterative code that should be preserved and rerun.",
        "The result requires generated files, charts, tables, or structured computation.",
    )
    when_not_to_use = (
        "A dedicated file tool can perform the operation deterministically.",
        "The user has not authorized code execution or the required runtime is unavailable.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Run a reproducible data transformation",
            input={
                "language": "python",
                "filename": "clean_sales.py",
                "code": (
                    "from pathlib import Path\n"
                    "source = Path('inputs/sales.csv')\n"
                    "print(source.stat().st_size)\n"
                ),
                "timeout": 120,
            },
            description=(
                "Persist a bounded script, execute it in Sandbox, and inspect the "
                "saved log plus declared output files."
            ),
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "language": {
                "type": "string",
                "enum": ["python", "node", "shell"],
                "default": "python",
            },
            "filename": {
                "type": "string",
                "maxLength": 160,
                "description": "scripts/ 下的脚本名",
            },
            "code": {
                "type": "string",
                "maxLength": MAX_CODE_CHARS,
            },
            "arguments": {
                "type": "array",
                "maxItems": MAX_ARGUMENTS,
                "items": {"type": "string", "maxLength": 2000},
            },
            "timeout": {
                "type": "number",
                "minimum": 1,
                "maximum": MAX_TIMEOUT,
            },
        },
        "required": ["filename", "code"],
        "additionalProperties": False,
    }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
        language = str(args.get("language") or "python").strip().lower()
        if language not in {"python", "node", "shell"}:
            return ToolResult(content="不支持的 code_execute language", is_error=True)
        filename = str(args.get("filename") or "").strip()
        if (
            not filename
            or Path(filename).name != filename
            or filename in {".", ".."}
        ):
            return ToolResult(content="filename 必须是 scripts/ 下的文件名", is_error=True)
        code = args.get("code")
        if not isinstance(code, str) or not code.strip():
            return ToolResult(content="code 必须是非空字符串", is_error=True)
        if len(code) > MAX_CODE_CHARS:
            return ToolResult(
                content=f"code 超过 {MAX_CODE_CHARS} 字符上限", is_error=True)
        raw_arguments = args.get("arguments") or []
        if not isinstance(raw_arguments, list):
            return ToolResult(content="arguments 必须是字符串数组", is_error=True)
        arguments = [str(item) for item in raw_arguments[:MAX_ARGUMENTS]]
        suffix = {
            "python": ".py",
            "node": ".js",
            "shell": ".sh",
        }[language]
        if not filename.lower().endswith(suffix):
            filename += suffix
        try:
            script_path = resolve_in_workspace(ctx, f"scripts/{filename}")
            log_path = resolve_in_workspace(ctx, f"logs/{Path(filename).stem}.log")
        except (PathOutsideWorkspaceError, ValueError) as exc:
            return ToolResult(content=str(exc), is_error=True)
        if classify_secret_path(script_path, ctx.workspace_root) is not None:
            return ToolResult(content="拒绝把代码写入敏感路径", is_error=True)
        try:
            atomic_write_text(script_path, code)
        except (OSError, UnsafeFileError, FileChangedError) as exc:
            return ToolResult(content=f"脚本保存失败: {exc}", is_error=True)

        in_container = (
            ctx.environment is not None
            and EnvironmentKind(ctx.environment.kind) is EnvironmentKind.CONTAINER
        )
        interpreter = {
            "python": (
                "python3"
                if in_container
                else f'"{sys.executable}"' if os.name != "nt" else "python"
            ),
            "node": "node",
            "shell": "sh" if os.name != "nt" else "cmd",
        }[language]
        command = " ".join((
            interpreter,
            shlex.quote(str(script_path.relative_to(ctx.workspace_root))),
            *[shlex.quote(item) for item in arguments],
        ))
        timeout = args.get("timeout")
        result = await RunCommandTool().execute({
            "command": command,
            "cwd": ".",
            "timeout": timeout if timeout is not None else 120,
        }, ctx)
        log_text = "\n".join((
            f"language={language}",
            f"script={script_path.relative_to(ctx.workspace_root).as_posix()}",
            f"command={command}",
            f"exit_error={result.is_error}",
            "",
            result.content,
        ))
        try:
            atomic_write_text(log_path, log_text)
        except (OSError, UnsafeFileError, FileChangedError):
            pass
        return ToolResult(
            content=(
                f"{result.content}\n\n"
                f"script: {script_path.relative_to(ctx.workspace_root).as_posix()}\n"
                f"log: {log_path.relative_to(ctx.workspace_root).as_posix()}"
            ),
            is_error=result.is_error,
            data={
                "language": language,
                "script_path": script_path.relative_to(
                    ctx.workspace_root).as_posix(),
                "log_path": log_path.relative_to(ctx.workspace_root).as_posix(),
                **dict(result.data),
            },
        )


__all__ = ["CodeExecuteTool"]
