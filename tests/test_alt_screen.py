"""Alt Screen terminal backend tests."""

from __future__ import annotations

import os
import io
import sys

from krelcode.interfaces.ui.alt_screen import AltScreenSurface
from krelcode.interfaces.ui.tui.alt_screen_prompt import AltScreenPrompt
from krelcode.interfaces.ui.tui.selection import SelectionPoint
from krelcode.interfaces.ui.input_view import build_bottom_lines, build_input_window
from krelcode.interfaces.ui.tui.editor_layout import layout_text
from krelcode.core.events import (
    LLMStreamDelta,
    LLMThinkingDelta,
    RunFinished,
    RunStarted,
)
from krelcode.interfaces.ui.render import StreamRenderer
from krelcode.interfaces.ui.tui.mouse import MouseEvent


def test_alt_screen_owns_scroll_copy_click_and_restore(monkeypatch):
    output: list[str] = []
    copied: list[str] = []
    clicked: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda *_args, **_kwargs: os.terminal_size((20, 6)))
    surface = AltScreenSurface(
        write=output.append,
        clipboard=lambda text: copied.append(text) or True,
        color=False,
    )
    surface.set_click_handler(
        lambda kind, value: clicked.append((kind, value)) or True)
    surface.start()
    try:
        surface.write_transcript(
            "line0\nline1\nline2\nline3\nline4\n"
            "line5\nline6\nline7\nline8\nline9\n"
        )
        assert surface.follow_end is True
        assert surface.scroll_top == 4

        surface.write_transcript("tool result\n")
        surface.mark_tool(10)
        assert surface.handle_mouse(MouseEvent(0, 1, 6, True))
        assert surface.handle_mouse(MouseEvent(0, 1, 6, False))
        assert clicked == [("tool", "10")]
        assert surface.handle_mouse(MouseEvent(0, 1, 6, True))
        assert surface.handle_mouse(MouseEvent(0, 1, 6, False))
        assert clicked == [("tool", "10"), ("tool", "10")]

        surface.handle_viewport_key("pageup")
        assert surface.scroll_top < len(surface.transcript) - 6
        surface.handle_mouse(MouseEvent(65, 1, 1, True))

        surface.handle_viewport_key("home")
        assert surface.scroll_top == 0
        assert surface.handle_mouse(MouseEvent(0, 1, 1, True))
        assert surface.handle_mouse(MouseEvent(32, 4, 2, True))
        assert surface.handle_mouse(MouseEvent(0, 4, 2, False))
        assert copied == ["line0\nline"]
    finally:
        surface.stop(print_final=False)

    rendered = "".join(output)
    assert "\x1b[?1049h" in rendered
    assert "\x1b[?1049l" in rendered
    assert "\x1b[?1002h" in rendered
    assert "\x1b[?1002l" in rendered


def test_alt_screen_prompt_renders_fixed_input_and_status(monkeypatch):
    output: list[str] = []
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda *_args, **_kwargs: os.terminal_size((30, 8)))
    surface = AltScreenSurface(write=output.append, color=False)
    surface.start()
    try:
        prompt = AltScreenPrompt(surface, color=False)
        prompt.set_panels(["─ Context ─"])
        prompt.set_status("permission · default")
        prompt.update("❯ hello", ["/help  显示帮助"], cursor_row=0, cursor_column=7)

        rendered = "".join(output)
        assert "─ Context ─" in rendered
        assert "❯ hello" in rendered
        assert "/help" in rendered
        assert "permission · default" in rendered
        assert surface.input_visible is True

        prompt.hide()
        assert surface.input_visible is False
    finally:
        surface.stop(print_final=False)


def test_alt_screen_proxies_print_without_recursing(monkeypatch):
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda *_args, **_kwargs: os.terminal_size((30, 8)))
    surface = AltScreenSurface(color=False)
    surface.start()
    try:
        print("proxied output")
        assert surface.transcript[-1] == "proxied output"
    finally:
        surface.stop(print_final=False)
    rendered = stream.getvalue()
    assert "\x1b[?1049h" in rendered
    assert "\x1b[?1049l" in rendered


def test_alt_screen_keeps_one_bottom_input_and_renders_markdown(monkeypatch):
    output: list[str] = []
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda *_args, **_kwargs: os.terminal_size((50, 12)))
    surface = AltScreenSurface(write=output.append, color=False)
    surface.start()
    try:
        prompt = AltScreenPrompt(surface, color=False)
        prompt.show("❯ 你好")
        prompt.set_status("permission · default")
        prompt.submitted(raw=True)

        renderer = StreamRenderer(write=surface.write_transcript, color=False)
        answer = "当前工作区：\n\n- `quick.py`\n- **README.md**\n"
        renderer(RunStarted("你好"))
        renderer(LLMStreamDelta(answer))
        renderer(RunFinished(answer))

        assert surface.transcript[:2] == ["❯ 你好", "⏺ 当前工作区："]
        rendered = "\n".join(surface.transcript)
        assert "• quick.py" in rendered
        assert "• README.md" in rendered
        assert "`quick.py`" not in rendered
        assert "**README.md**" not in rendered
        assert surface.status == "permission · default"
        assert surface.input_visible is False
    finally:
        surface.stop(print_final=False)


def test_thinking_block_starts_expanded_and_toggles_in_place(monkeypatch):
    output: list[str] = []
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda *_args, **_kwargs: os.terminal_size((60, 14)))
    surface = AltScreenSurface(
        write=output.append, color=False, show_thinking=True)
    surface.start()
    surface.set_click_handler(
        lambda kind, value: (
            surface.toggle_thinking(int(value))
            if kind == "thinking" else False
        ))
    try:
        surface.begin_thinking_turn()
        surface.append_thinking_delta("# 分析\n\n- **检查文件**")
        surface.write_transcript("✻ 模型思考完成 · 点击展开\n")
        surface.mark_thinking()

        # 对齐 pi hideThinkingBlock=false：默认展开
        expanded = "\n".join(surface._content_lines())
        assert "▼ ✻ Thinking · 点击折叠" in expanded
        assert "检查文件" in expanded

        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(0, 1, 1, False))
        collapsed = "\n".join(surface._content_lines())
        assert "▶ ✻ Thinking · 点击展开" in collapsed
        assert "检查文件" not in collapsed

        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(0, 1, 1, False))
        expanded_again = "\n".join(surface._content_lines())
        assert "▼ ✻ Thinking · 点击折叠" in expanded_again
        assert "  ▌ 分析" in expanded_again
    finally:
        surface.stop(print_final=False)


def test_renderer_slash_thinking_toggles_alt_screen_block(monkeypatch):
    output: list[str] = []
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda *_args, **_kwargs: os.terminal_size((60, 14)))
    surface = AltScreenSurface(
        write=output.append, color=False, show_thinking=True)
    surface.start()
    try:
        surface.begin_thinking_turn()
        renderer = StreamRenderer(
            write=surface.write_transcript,
            color=False,
            on_thinking_line=surface.mark_thinking,
            on_thinking_delta=surface.append_thinking_delta,
            tool_lines_clickable=True,
        )
        renderer.set_thinking_expander(surface.toggle_latest_thinking)
        renderer(RunStarted("q"))
        renderer(LLMThinkingDelta("需要先分析文件"))
        renderer(LLMStreamDelta("回答"))

        # 默认展开；/thinking 收起，再切换回展开
        expanded = "\n".join(surface._content_lines())
        assert "▼ ✻ Thinking · 点击折叠" in expanded
        assert "需要先分析文件" in expanded

        assert renderer.expand_thinking()
        collapsed = "\n".join(surface._content_lines())
        assert "▶ ✻ Thinking · 点击展开" in collapsed
        assert "需要先分析文件" not in collapsed

        assert renderer.expand_thinking()
        expanded_again = "\n".join(surface._content_lines())
        assert "▼ ✻ Thinking · 点击折叠" in expanded_again
        assert "需要先分析文件" in expanded_again
    finally:
        surface.stop(print_final=False)


def test_run_finished_replaces_last_streamed_assistant_segment(monkeypatch):
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda *_args, **_kwargs: os.terminal_size((60, 14)))
    surface = AltScreenSurface(write=lambda _text: None, color=False)
    surface.start()
    try:
        renderer = StreamRenderer(
            write=surface.write_transcript,
            color=False,
            show_thinking=False,
            on_stream_start=surface.begin_stream_reconcile,
            on_stream_replace=surface.replace_streamed_since,
        )
        renderer(RunStarted("q"))
        renderer(LLMStreamDelta("草稿"))
        renderer(RunFinished("最终 **答案**\n"))

        body = "\n".join(surface._content_lines())
        assert "⏺ 最终 答案" in body
        assert "草稿" not in body
    finally:
        surface.stop(print_final=False)


def test_selection_copies_only_dragged_columns(monkeypatch):
    import os

    output: list[str] = []
    copied: list[str] = []
    monkeypatch.setattr(
        "shutil.get_terminal_size",
        lambda *_args, **_kwargs: os.terminal_size((20, 6)),
    )
    surface = AltScreenSurface(
        write=output.append,
        clipboard=lambda text: copied.append(text) or True,
        color=False,
    )
    surface.start()
    try:
        surface.write_transcript("abcdefghij\n")
        assert surface.handle_mouse(MouseEvent(0, 2, 1, True))
        assert surface.handle_mouse(MouseEvent(32, 5, 1, True))
        assert surface.handle_mouse(MouseEvent(0, 5, 1, False))
        assert copied == ["bcde"]
    finally:
        surface.stop(print_final=False)
    assert "\x1b[7mbcde\x1b[27m" in "".join(output)


def test_multiline_input_collapses_around_cursor():
    text = "\n".join(f"line{i}" for i in range(20))
    window = build_input_window(text, 15, max_rows=8)
    assert window.hidden_top > 0
    assert window.hidden_bottom > 0
    assert window.cursor_offset < len(window.lines)
    assert "line15" in "\n".join(window.lines)
    assert "line0" not in "\n".join(window.lines)


def test_multiline_input_hides_counts_in_borders():
    text = "\n".join(f"line{i}" for i in range(20))
    bottom, window = build_bottom_lines(
        text=text,
        cursor_row=15,
        panels=(),
        status="status",
        suggestions=(),
        columns=80,
        rows=24,
        color=False,
        visible=True,
    )
    joined = "\n".join(bottom)
    assert "↑" in joined and "↓" in joined
    assert "行" in joined
    assert "…" not in joined
    assert len(window.lines) <= 7
    assert len(bottom) <= 11


def test_editor_layout_wraps_by_display_width_and_tracks_cursor():
    layout = layout_text("abcdefghij", 0, 9, width=4)
    assert [row.text for row in layout.rows] == ["abcd", "efgh", "ij"]
    assert (layout.cursor_row, layout.cursor_column) == (2, 1)

    cjk = layout_text("中文中文", 0, 4, width=4)
    assert [row.text for row in cjk.rows] == ["中文", "中文"]
    assert (cjk.cursor_row, cjk.cursor_column) == (1, 0)

    words = layout_text("hello world again", 0, 17, width=11)
    assert [row.text for row in words.rows] == ["hello ", "world again"]
    assert (words.cursor_row, words.cursor_column) == (1, 11)

    hanging = layout_text(
        "❯ hello world again",
        0,
        len("❯ hello world again"),
        width=11,
        continuation_indent=2,
    )
    assert [row.text for row in hanging.rows] == [
        "❯ hello ", "  world ", "  again",
    ]
    assert (hanging.cursor_row, hanging.cursor_column) == (2, 7)


def test_input_click_maps_screen_cell_to_visual_row(monkeypatch):
    import shutil
    from krelcode.interfaces.ui import input_view
    from krelcode.interfaces.ui.tui.mouse import MouseEvent

    columns, rows = 80, 24
    monkeypatch.setattr(input_view, "_terminal_size", lambda: (rows, columns))
    surface = AltScreenSurface(color=False)
    prompt = AltScreenPrompt(surface, color=False)
    surface.set_input(
        "abcdef",
        cursor_row=0,
        cursor_column=0,
        visible=True,
    )
    bottom = surface._bottom_lines(columns)
    top = rows - len(bottom) + surface._input_window.top_index
    event = MouseEvent(0, 4, top + 1, pressed=True)
    assert prompt.input_click(event) == (0, 3)


def test_alt_screen_start_resets_selection():
    surface = AltScreenSurface(write=lambda _text: None, color=False)
    surface.selection.begin(SelectionPoint(1, 2))
    surface.start()
    try:
        assert surface.selection.anchor is None
    finally:
        surface.stop(print_final=False)


def test_transcript_role_blocks_are_separated_by_blank_rows() -> None:
    from krelcode.interfaces.ui.role_style import ROLE_ANSWER, ROLE_THINKING, ROLE_USER
    from krelcode.interfaces.ui.tui.graphemes import strip_ansi

    surface = AltScreenSurface(write=lambda _text: None, color=True)
    surface.set_transcript_role(ROLE_USER)
    surface.write_transcript("❯ 问题\n")
    surface.set_transcript_role("")
    surface.set_transcript_role(ROLE_THINKING)
    surface.write_transcript("✻ Thinking\n")
    surface.set_transcript_role("")
    surface.set_transcript_role(ROLE_ANSWER)
    surface.write_transcript("回答\n")

    assert [strip_ansi(row) for row in surface.transcript] == [
        "❯ 问题", "", "✻ Thinking", "", "回答",
    ]


def test_submitted_prompt_clears_draft_and_restores_prompt_box(monkeypatch):
    output: list[str] = []
    monkeypatch.setattr(
        "shutil.get_terminal_size",
        lambda *_args, **_kwargs: os.terminal_size((50, 12)),
    )
    surface = AltScreenSurface(write=output.append, color=False)
    surface.start()
    try:
        prompt = AltScreenPrompt(surface, color=False)
        prompt.update("❯ query", [], cursor_row=0, cursor_column=7)
        prompt.submitted(raw=True)
        assert surface.input_visible is False
        assert surface.input_text == ""
        assert surface.transcript == ["❯ query"]

        prompt.resume_or_show("↳ ")
        assert surface.input_visible is True
        assert surface.input_text == "↳ "
        assert "query" not in surface.input_text
    finally:
        surface.stop(print_final=False)
