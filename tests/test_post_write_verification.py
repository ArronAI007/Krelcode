"""写入/编辑后的默认语法自检：立即反馈，不执行代码。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.builtin.edit_file import EditFileTool
from krelcode.execution.tools.builtin.write_file import WriteFileTool


def _run(coro):
    return asyncio.run(coro)


def test_write_file_reports_invalid_python_syntax_but_writes(tmp_path: Path):
    ctx = ToolContext(workspace_root=tmp_path)
    result = _run(WriteFileTool().execute(
        {"path": "broken.py", "content": "def broken(:\n    pass\n"}, ctx))

    assert result.is_error
    assert result.data.get("syntax_error") is True
    assert "[auto-verify] 语法检查失败" in result.content
    assert "broken.py" in result.content
    assert (tmp_path / "broken.py").read_text() == "def broken(:\n    pass\n"


def test_write_file_valid_python_and_non_python_are_untouched(tmp_path: Path):
    ctx = ToolContext(workspace_root=tmp_path)
    ok = _run(WriteFileTool().execute(
        {"path": "ok.py", "content": "x = 1\n"}, ctx))
    assert not ok.is_error
    assert "syntax_error" not in ok.data

    note = _run(WriteFileTool().execute(
        {"path": "notes.txt", "content": "def broken(:\n"}, ctx))
    assert not note.is_error
    assert "syntax_error" not in note.data


def test_edit_file_reports_syntax_introduced_by_edit(tmp_path: Path):
    (tmp_path / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    ctx = ToolContext(workspace_root=tmp_path)
    broken = _run(EditFileTool().execute(
        {"path": "mod.py", "old_string": "return 1", "new_string": "return ("},
        ctx))

    assert broken.is_error
    assert broken.data.get("syntax_error") is True
    assert "语法检查失败" in broken.content

    fixed = _run(EditFileTool().execute(
        {"path": "mod.py", "old_string": "return (", "new_string": "return 2"},
        ctx))
    assert not fixed.is_error
    assert "syntax_error" not in fixed.data
