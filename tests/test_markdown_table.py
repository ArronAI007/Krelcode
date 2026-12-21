"""Terminal Markdown table rendering tests."""

from __future__ import annotations

import os

from krelcode.ui.terminal_markdown import (
    MarkdownStream,
    render_markdown,
)
from krelcode.ui.tui.graphemes import display_width, strip_ansi


TABLE = """项目 | 定位 | 数据结构 | License | 自托管 | 备注
--- | :---: | --- | --- | --- | ---:
**Mem0** | 记忆层库 + 服务 | 向量（+可选图） | Apache-2.0 | ✅ | 默认嵌入式 store，生产建议外部向量库
Graphiti | 实时时序知识图谱 | 双时态图 + 向量 + 全文 | Apache-2.0 | ✅ | Neo4j / FalkorDB / Kuzu
"""


def _width(monkeypatch, columns: int) -> None:
    monkeypatch.setattr(
        "krelcode.ui.terminal_markdown.shutil.get_terminal_size",
        lambda *_args, **_kwargs: os.terminal_size((columns, 30)),
    )


def test_render_markdown_draws_box_table_and_inline_styles(monkeypatch) -> None:
    _width(monkeypatch, 120)
    rendered = render_markdown(TABLE, enabled=True)
    plain_lines = [strip_ansi(line) for line in rendered.splitlines()]
    assert plain_lines[0].startswith("┌") and plain_lines[-1].startswith("└")
    assert any(line.startswith("├") for line in plain_lines)
    assert any("项目" in line and "License" in line for line in plain_lines)
    assert any("Apache-2.0" in line for line in plain_lines)
    assert "\x1b[1m" in rendered  # 单元格内 Markdown 加粗仍生效
    assert "| ---" not in rendered
    assert all(display_width(line) <= 119 for line in rendered.splitlines())


def test_render_markdown_wraps_wide_table_to_terminal(monkeypatch) -> None:
    _width(monkeypatch, 60)
    md = (
        "列一 | 列二\n"
        "--- | ---\n"
        "很长的第一种内容需要自动换行 | 很长的第二种内容同样需要自动换行\n"
    )
    rendered = render_markdown(md, enabled=False)
    lines = rendered.splitlines()
    assert lines[0].startswith("┌") and lines[-1].startswith("└")
    assert all(display_width(line) <= 59 for line in lines)
    assert "列一" in rendered and "列二" in rendered


def test_render_markdown_does_not_treat_code_fence_as_table(monkeypatch) -> None:
    _width(monkeypatch, 100)
    md = "```\n| a | b |\n|---|---|\n| 1 | 2 |\n```"
    rendered = render_markdown(md, enabled=False)
    lines = rendered.splitlines()
    assert not any(line.startswith("┌") for line in lines)
    assert "  ┌─ code" in rendered
    assert "  │ | a | b |" in rendered


def test_markdown_stream_buffers_and_renders_complete_table(monkeypatch) -> None:
    _width(monkeypatch, 120)
    stream = MarkdownStream(enabled=False)
    chunks = [
        "前面一段。\n\n",
        "项目 | 定位 | 数据结构 | License | 自托管 | 备注\n",
        "--- | --- | --- | --- | --- | ---\n",
        "**Mem0** | 记忆层库 | 向量 | Apache-2.0 | ✅ | 默认嵌入式\n",
        "Graphiti | 图谱 | 双时态图 | Apache-2.0 | ✅ | Neo4j\n",
        "\n后面一段。\n",
    ]
    output = "".join(stream.feed(chunk) for chunk in chunks)
    output += stream.finish()
    assert "前面一段。" in output
    assert output.count("┌") == 1
    assert "├" in output and "└" in output
    assert "| ---" not in output
    assert output.index("└") < output.index("后面一段。")
