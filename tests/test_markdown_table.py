"""Terminal Markdown table rendering tests."""

from __future__ import annotations

import os

from krelcode.interfaces.ui.terminal_markdown import MarkdownStream, render_markdown
from krelcode.interfaces.ui.tui.graphemes import display_width, strip_ansi


TABLE = """项目 | 定位 | 数据结构 | License | 自托管 | 备注
--- | :---: | --- | --- | --- | ---:
**Mem0** | 记忆层库 + 服务 | 向量（+可选图） | Apache-2.0 | ✅ | 默认嵌入式 store，生产建议外部向量库
Graphiti | 实时时序知识图谱 | 双时态图 + 向量 + 全文 | Apache-2.0 | ✅ | Neo4j / FalkorDB / Kuzu
"""


def _width(monkeypatch, columns: int) -> None:
    monkeypatch.setattr(
        "krelcode.interfaces.ui.terminal_markdown.shutil.get_terminal_size",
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


def test_separatorless_search_snippets_render_as_tables(monkeypatch) -> None:
    from krelcode.core.messages import ToolCall
    from krelcode.interfaces.ui.render import colorize_diff
    from krelcode.interfaces.ui.stream_format import ToolOutputRecord
    from krelcode.interfaces.ui.tool_blocks import expanded_panel_lines
    from krelcode.interfaces.ui.tui.markdown_table import render_text_tables

    lines = [
        "Benchmark | Old | New | Tokens | Latency p50",
        "LoCoMo | 71.4 | 92.5 | 7.0K | 0.88s",
        "All benchmarks run on the same model stack.",
    ]
    rendered = render_text_tables(
        lines, inline=lambda text: text, enabled=False, max_width=100)
    assert any(line.startswith("┌") for line in rendered)
    assert any("LoCoMo" in line and "0.88s" in line for line in rendered)
    assert rendered[-1] == "All benchmarks run on the same model stack."

    raw = render_text_tables(
        lines, inline=lambda text: text, enabled=False, max_width=100,
        allow_separatorless=False)
    assert raw == lines

    _width(monkeypatch, 140)
    content = "\n".join(lines + [
        "## Research Highlights",
        "- 92.5 on LoCoMo -- +21 points",
    ])
    record = ToolOutputRecord(
        index=1,
        tool_call=ToolCall("c1", "web_search", {"query": "mem0"}),
        content=content,
    )
    expanded = "\n".join(expanded_panel_lines(
        record, width=120, color=False, colorize_diff=colorize_diff,
        limit_lines=120, limit_chars=12_000,
    ))
    assert "┌" in expanded and "LoCoMo" in expanded
    assert "▌ Research Highlights" in expanded
    assert "• 92.5 on LoCoMo" in expanded

    other = ToolOutputRecord(
        index=2,
        tool_call=ToolCall("c2", "read_file", {"path": "flags.py"}),
        content="FLAG_A | FLAG_B | FLAG_C\nFLAG_D | FLAG_E | FLAG_F",
    )
    other_lines = "\n".join(expanded_panel_lines(
        other, width=120, color=False, colorize_diff=colorize_diff,
        limit_lines=120, limit_chars=12_000,
    ))
    assert "FLAG_A | FLAG_B | FLAG_C" in other_lines


def test_markdown_stream_handles_markers_split_across_tiny_chunks(monkeypatch) -> None:
    _width(monkeypatch, 100)
    md = (
        "当前目录是 `/tmp/demo`：\n\n"
        "- **仅当前这一层**（`maxdepth 1`）：共有 **1 个普通文件**，也就是 `.DS_Store`。\n"
        "- **递归统计**：共有 **319,962 个普通文件**。\n\n"
        "| 统计范围 | 数量 |\n"
        "| --- | --- |\n"
        "| 顶层可见条目 | 1 |\n"
        "| 递归普通文件 | 319,969 |\n"
    )
    for size in (1, 2, 3, 5):
        stream = MarkdownStream(enabled=False)
        output = "".join(
            stream.feed(md[index:index + size])
            for index in range(0, len(md), size)
        )
        output += stream.finish()
        assert "**" not in output
        assert "`" not in output
        assert "• 仅当前这一层" in output
        assert "• 递归统计" in output
        assert output.count("┌") == 1
        assert "| ---" not in output
