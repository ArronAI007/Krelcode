"""write_file：覆盖写/新建文件，自动创建父目录。"""

from __future__ import annotations

import hashlib
from typing import Any, Dict

from krelcode.contracts.tool import ToolContext
from krelcode.contracts.tool import (
    SideEffectKind,
    ToolResult,
    ToolSideEffectContract,
)
from krelcode.core.fsutils import FileChangedError, UnsafeFileError, read_text_file_with_snapshot
from ..paths import (
    PathOutsideWorkspaceError,
    atomic_write_text,
    resolve_in_workspace,
)
from krelcode.core.tool_prompt import ToolPromptExample
from .post_write_verification import python_syntax_feedback


class WriteFileTool:
    name = "write_file"
    # 同路径 + 同内容（request_digest 已含 content）重放不改变状态；逻辑操作 ID
    # 用 path，使模型重试同一写入（tool_call_id 变化）仍映射到同一 effect。
    side_effect_contract = ToolSideEffectContract(
        kind=SideEffectKind.FILE_MUTATION,
        replay_safe=True,
        idempotent=True,
        preflight_check="inspect current file content",
        compensation="restore pre-image captured before the mutation",
        compensation_tool="restore_file",
        compensation_idempotent=True,
        auto_compensate=True,
        metadata={"capture_file_pre_image": True},
        idempotency_capability="request_key",
        operation_id_argument="path",
    )
    description = (
        "把工作区内文件覆盖写为给定内容（文件不存在则创建，自动建父目录）。"
        "局部修改请优先用 edit_file，避免整文件重写。"
    )
    prompt = """\
Use write_file to create a new file or intentionally replace an entire existing
file when the full final content is known.

- Read an existing target before overwriting it. Preserve content that the task
  did not ask to change, along with the repository's encoding and newline style.
- For a localized change, use edit_file instead of rewriting the whole file.
- Do not overwrite generated, vendored, lock, configuration, or user-owned files
  unless they are in scope and their regeneration/ownership rules are understood.
- The content argument must be the complete final file body, not a patch or
  fragment.
- After writing, inspect the result and run the narrowest relevant verification.
- File mutations must remain ordered. Do not race write_file against another
  edit or command that mutates the same path.
"""
    when_to_use = (
        "A new text file must be created with a complete initial body.",
        "An existing file intentionally needs a complete replacement and the result is fully known.",
    )
    when_not_to_use = (
        "A localized edit can safely express the change with edit_file.",
        "The complete final content is unknown or would discard unrelated user work.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Create a new source file",
            input={
                "path": "src/example/widget.py",
                "content": (
                    "class Widget:\n"
                    "    \"\"\"Minimal widget implementation.\"\"\"\n"
                ),
            },
            description="Provide the complete final file body for a new file.",
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件路径（相对路径基于工作区根）"},
            "operation_id": {
                "type": "string",
                "description": (
                    "可选：显式逻辑操作 ID（同一次操作重试时复用，"
                    "用于幂等去重与副作用身份稳定）"
                ),
            },
            "content": {"type": "string", "description": "完整文件内容"},
        },
        "required": ["path", "content"],
    }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            path = resolve_in_workspace(ctx, str(args.get("path", "")))
        except (PathOutsideWorkspaceError, ValueError) as e:
            return ToolResult(content=str(e), is_error=True)

        content = args.get("content")
        if not isinstance(content, str):
            return ToolResult(content="content 必须是字符串", is_error=True)
        if path.is_dir():
            return ToolResult(content=f"目标是已存在的目录: {path}", is_error=True)

        existed = path.exists()
        snapshot = None
        registry = ctx.services.file_versions
        if existed:
            try:
                current_text, snapshot = read_text_file_with_snapshot(path)
            except (OSError, UnsafeFileError, FileChangedError) as e:
                return ToolResult(content=f"读取目标失败: {e}", is_error=True)
            expected_digest = (
                registry.get(str(path)) if registry is not None else None
            )
            if (
                expected_digest is not None
                and hashlib.sha256(
                    current_text.encode("utf-8")).hexdigest() != expected_digest
            ):
                return ToolResult(
                    content=(
                        f"文件在读取后已被外部修改，已拒绝覆盖: {path}。"
                        "请重新读取该文件后再决定写入内容。"
                    ),
                    is_error=True,
                )
        try:
            atomic_write_text(path, content, expected=snapshot)
        except (OSError, UnsafeFileError, FileChangedError) as e:
            return ToolResult(content=f"写入失败: {e}", is_error=True)
        if registry is not None:
            registry.record(
                str(path), hashlib.sha256(content.encode("utf-8")).hexdigest())

        verb = "覆盖" if existed else "创建"
        n_lines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
        message = (
            f"已{verb} {path}（{len(content.encode('utf-8'))} 字节，{n_lines} 行）")
        data: Dict[str, Any] = {
            "path": str(path),
            "created": not existed,
            "bytes": len(content.encode("utf-8")),
        }
        feedback = python_syntax_feedback(path, ctx)
        if feedback is not None:
            data["syntax_error"] = True
            return ToolResult(
                content=f"{message}\n{feedback}",
                is_error=True,
                data=data,
            )
        return ToolResult(content=message, data=data)
