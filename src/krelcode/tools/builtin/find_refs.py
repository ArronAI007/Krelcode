"""find_refs：ast 级 Python 符号引用查找（语法感知，区别于文本 grep）。

对每个 .py 文件做 ast.parse（失败静默跳过），分类收集：
- [def]    函数/类定义（FunctionDef/AsyncFunctionDef/ClassDef）
- [ref]    名字引用（Name.id）与属性访问（Attribute.attr，方法/属性调用）
- [import] 导入（ImportFrom 的 alias.name / alias.asname）

优势：不会被字符串/注释里的同名词干扰（grep 会），且能区分定义与使用。
"""

from __future__ import annotations

import ast
import asyncio
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

from ...contracts.tool import ToolContext
from krelcode.contracts.tool import ToolResult, ToolTier, TurnAbortSignal
from ..fsutils import is_hidden_file, is_pruned_dir
from ..paths import (
    PathOutsideWorkspaceError, resolve_in_workspace, safe_file_in_workspace,
)
from ..prompt import ToolPromptExample
from ...core.secret_guard import classify_secret_path

DEFAULT_MAX_RESULTS = 100
MAX_RESULT_LIMIT = 500
SNIPPET_MAX_CHARS = 120


class _RefVisitor(ast.NodeVisitor):
    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.hits: List[Tuple[int, str]] = []   # (lineno, kind)

    def _add(self, lineno: int, kind: str) -> None:
        pair = (lineno, kind)
        if pair not in self.hits:
            self.hits.append(pair)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == self.symbol:
            self._add(node.lineno, "ref")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == self.symbol:
            self._add(node.lineno, "ref")
        self.generic_visit(node)

    def _visit_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        if node.name == self.symbol:
            self._add(node.lineno, "def")
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name == self.symbol:
            self._add(node.lineno, "def")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name == self.symbol or alias.asname == self.symbol:
                self._add(node.lineno, "import")
        self.generic_visit(node)


class FindRefsTool:
    read_only = True
    tool_tier = ToolTier.DISCOVERABLE
    name = "find_refs"
    description = (
        "在工作区的 Python 文件中按 ast 语法查找符号引用（类/函数/变量/方法），"
        "分类为 [def] 定义 / [ref] 引用 / [import] 导入，输出 '路径:行号: [类型] 源码行'。"
        "比 grep 精确：不受字符串与注释里的同名词干扰。可用 path 限定子目录。"
    )
    prompt = """\
Use find_refs before changing a public symbol, signature, shared behavior, or
Python API. Review relevant definitions, imports, callers, and nearby tests to
understand behavioral assumptions rather than editing every match mechanically.
Use grep for non-Python files or textual occurrences that are not semantic symbol
references.
"""
    when_to_use = (
        "A Python class, function, variable, or method is about to change.",
        "Semantic references are needed without string/comment false positives.",
    )
    when_not_to_use = (
        "The task concerns a non-Python file or ordinary text search.",
        "A definition is already known and direct reads are sufficient.",
    )
    prompt_examples = (
        ToolPromptExample(
            title="Find symbol references before an API change",
            input={
                "symbol": "ToolPromptSpec",
                "path": "src",
                "max_results": 50,
            },
            description=(
                "Discover likely call sites in the affected source tree, then "
                "verify semantic details with reads or LSP evidence."
            ),
        ),
    )
    prompt_version = "1"
    parameters: Dict[str, Any] = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "要查找的符号名（精确匹配）"},
            "path": {"type": "string", "description": "起始目录（相对工作区根，缺省全工作区）"},
            "max_results": {"type": "integer", "description": f"最多返回条数（默认 {DEFAULT_MAX_RESULTS}）"},
        },
        "required": ["symbol"],
    }

    async def execute(self, args: Dict[str, Any], ctx: ToolContext) -> ToolResult:
        symbol = args.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            return ToolResult(content="symbol 必须是非空字符串", is_error=True)
        symbol = symbol.strip()
        try:
            base = resolve_in_workspace(ctx, str(args.get("path") or "."))
        except (PathOutsideWorkspaceError, ValueError) as e:
            return ToolResult(content=str(e), is_error=True)
        if not base.is_dir():
            return ToolResult(content=f"目录不存在: {base}", is_error=True)
        max_results = _clamp(args.get("max_results"))

        root = ctx.workspace_root.resolve()
        lines_out, truncated, files_scanned = await asyncio.to_thread(
            _scan_refs, base, ctx.workspace_root, root, symbol,
            max_results, ctx.abort)

        if not lines_out:
            return ToolResult(
                content=f"未找到符号 {symbol!r} 的引用（扫描 {files_scanned} 个 Python 文件）",
                data={"count": 0})
        note = f"\n[已达上限 {max_results} 条；可缩小 path 范围]" if truncated else ""
        header = f"符号 {symbol!r} 共 {len(lines_out)} 处:"
        return ToolResult(
            content=header + "\n" + "\n".join(lines_out) + note,
            data={"count": len(lines_out), "truncated": truncated})


def _scan_refs(
    base: Path,
    workspace_root: Path,
    root: Path,
    symbol: str,
    max_results: int,
    abort: TurnAbortSignal,
) -> tuple[List[str], bool, int]:
    abort.check()
    lines_out: List[str] = []
    truncated = False
    files_scanned = 0
    for py_file in _iter_py_files(base, workspace_root):
        abort.check()
        files_scanned += 1
        hits = _scan_file(py_file, symbol)
        if not hits:
            continue
        try:
            source_lines = py_file.read_text(
                encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        rel = _rel(py_file, root)
        for lineno, kind in sorted(hits):
            snippet = (
                source_lines[lineno - 1].strip()
                if 0 < lineno <= len(source_lines) else ""
            )
            if len(snippet) > SNIPPET_MAX_CHARS:
                snippet = snippet[:SNIPPET_MAX_CHARS] + "…"
            lines_out.append(f"{rel}:{lineno}: [{kind}] {snippet}")
            if len(lines_out) >= max_results:
                truncated = True
                break
        if truncated:
            break
    return lines_out, truncated, files_scanned


def _iter_py_files(base: Path, workspace_root: Path) -> Iterator[Path]:
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(
            d for d in dirs
            if not is_pruned_dir(d) and not Path(root, d).is_symlink())
        for name in sorted(files):
            if not name.endswith(".py") or is_hidden_file(name):
                continue
            path = Path(root) / name
            if not safe_file_in_workspace(path, workspace_root):
                continue
            if classify_secret_path(path, workspace_root) is not None:
                continue
            yield path


def _scan_file(path: Path, symbol: str) -> List[Tuple[int, str]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    except (SyntaxError, OSError, ValueError):
        return []          # 语法损坏/不可读的文件静默跳过
    visitor = _RefVisitor(symbol)
    visitor.visit(tree)
    return visitor.hits


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _clamp(value: Any) -> int:
    try:
        return max(1, min(int(value), MAX_RESULT_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_MAX_RESULTS
