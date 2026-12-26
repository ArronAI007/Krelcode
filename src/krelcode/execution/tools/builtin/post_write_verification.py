"""写入/编辑后的轻量自检：Python 语法立即反馈，不执行代码。

默认验证闭环的第一步：语法都不可能通过的文件不应该让模型等到用户/测试阶段
才发现。与 check_syntax 共用 ast.parse 语义，但只针对刚写入的文件、开销极小。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Optional

from krelcode.contracts.tool import ToolContext
from krelcode.core.secret_guard import classify_secret_path

_PYTHON_SUFFIXES = frozenset({".py", ".pyi"})


def python_syntax_feedback(path: Path, ctx: ToolContext) -> Optional[str]:
    """返回语法错误提示；非 Python 文件、敏感文件或语法正常时返回 None。"""
    if path.suffix.lower() not in _PYTHON_SUFFIXES:
        return None
    root = ctx.workspace_root.resolve()
    try:
        relative = path.resolve().relative_to(root).as_posix()
    except (OSError, ValueError):
        return None
    if classify_secret_path(path, root) is not None:
        return None
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        ast.parse(source, filename=relative)
    except SyntaxError as exc:
        return (
            f"[auto-verify] 语法检查失败 {relative}:{exc.lineno or 0}:"
            f"{exc.offset or 0}: {exc.msg}\n"
            "文件已写入，但请先修复语法错误再继续验证。"
        )
    return None


__all__ = ["python_syntax_feedback"]
