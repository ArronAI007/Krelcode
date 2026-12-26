"""全屏页的 pi 对齐功能：搜索、提示跳转、滚动条、退出输出。"""

from __future__ import annotations

import os

import pytest

from krelcode.core.events import ToolCallCompleted, ToolCallStarted
from krelcode.core.messages import ToolCall
from krelcode.interfaces.ui.alt_screen import AltScreenSurface, strip_ansi
from krelcode.interfaces.ui.render import StreamRenderer
from krelcode.interfaces.ui.tui.mouse import MouseEvent


@pytest.fixture(autouse=True)
def _size(monkeypatch):
    monkeypatch.setattr(
        "shutil.get_terminal_size",
        lambda *_a, **_k: os.terminal_size((40, 10)),
    )


def _surface(**kwargs) -> AltScreenSurface:
    surface = AltScreenSurface(
        write=kwargs.pop("write", lambda text: None),
        clipboard=kwargs.pop("clipboard", lambda text: True),
        color=False,
        **kwargs,
    )
    return surface


def _lines(surface: AltScreenSurface) -> list[str]:
    return surface.viewport.content


# ---- 搜索 -----------------------------------------------------------------

def test_search_finds_matches_and_scrolls_to_first() -> None:
    surface = _surface()
    surface.start()
    try:
        for index in range(30):
            surface.write_transcript(f"row {index} needle here\n")
        surface.render(force=True)
        assert surface.handle_viewport_key("search")
        assert surface.search.active
        surface.handle_viewport_key("search-text:n")
        surface.handle_viewport_key("search-text:e")
        assert surface.search.query == "ne"
        assert len(surface.search.matches) == 30
        # 从当前视口往下找第一条（follow_end 时视口在末尾）
        assert surface.search.matches[surface.search.index] >= surface.scroll_top
        bottom = "\n".join(surface._bottom_lines(40))
        assert "搜索: ne" in bottom and "/30" in bottom
    finally:
        surface.stop(print_final=False)


def test_search_step_wraps_and_scrolls() -> None:
    surface = _surface()
    surface.start()
    try:
        for index in range(30):
            surface.write_transcript(f"row {index} hit\n")
        surface.render(force=True)
        surface.handle_viewport_key("search")
        surface.handle_viewport_key("search-text:hit")
        start = surface.search.index
        surface.handle_viewport_key("search-next")
        assert surface.search.index == (start + 1) % len(surface.search.matches)
        for _ in range(len(surface.search.matches) - 1):
            surface.handle_viewport_key("search-next")
        assert surface.search.index == start, "循环下一步应回到起点"
        surface.handle_viewport_key("search-prev")
        assert surface.search.index == (
            start - 1) % len(surface.search.matches)
        row = surface.search.matches[surface.search.index]
        assert surface.scroll_top <= row < surface.scroll_top + surface._viewport_height
    finally:
        surface.stop(print_final=False)


def test_search_backspace_and_close() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.write_transcript("alpha\nbeta\n")
        surface.handle_viewport_key("search")
        surface.handle_viewport_key("search-text:beta")
        assert surface.search.matches
        surface.handle_viewport_key("search-backspace")
        assert surface.search.query == "bet"
        surface.handle_viewport_key("search-close")
        assert not surface.search.active
        assert surface.search.query == ""
        assert surface.search.matches == []
    finally:
        surface.stop(print_final=False)


def test_search_highlights_visible_matches() -> None:
    written: list[str] = []
    surface = _surface(write=written.append)
    surface.start()
    try:
        surface.write_transcript("find me here\n")
        surface.render(force=True)
        surface.handle_viewport_key("search")
        surface.handle_viewport_key("search-text:find")
        written.clear()
        surface.render(force=True)
        assert "\x1b[7mfind\x1b[27m" in "".join(written)
    finally:
        surface.stop(print_final=False)


def test_search_without_matches_shows_none() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.write_transcript("alpha\n")
        surface.handle_viewport_key("search")
        surface.handle_viewport_key("search-text:zzz")
        assert surface.search.matches == []
        assert surface.search.index == -1
        assert "无匹配" in "\n".join(surface._bottom_lines(40))
    finally:
        surface.stop(print_final=False)


# ---- 提示消息跳转 ---------------------------------------------------------

def test_prompt_jump_between_marks() -> None:
    surface = _surface()
    surface.start()
    try:
        for turn in range(4):
            surface.write_transcript(f"user {turn}\n")
            surface.mark_prompt()
            for line in range(8):
                surface.write_transcript(f"answer {turn}.{line}\n")
        surface.render(force=True)
        assert surface.handle_viewport_key("prompt-prev") is True
        assert surface.follow_end is False
        first = surface.scroll_top
        assert surface.handle_viewport_key("prompt-prev") is True
        second = surface.scroll_top
        assert second < first or second == 0
        assert surface.handle_viewport_key("prompt-next") is True
        assert surface.scroll_top >= second
    finally:
        surface.stop(print_final=False)


def test_prompt_jump_without_marks_is_ignored() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.write_transcript("no prompts yet\n")
        assert surface.handle_viewport_key("prompt-prev") is False
        assert surface.handle_viewport_key("prompt-next") is False
    finally:
        surface.stop(print_final=False)


# ---- 滚动条 ---------------------------------------------------------------

def test_scrollbar_auto_hidden_when_content_fits() -> None:
    written: list[str] = []
    surface = _surface(write=written.append)
    surface.start()
    try:
        surface.write_transcript("only one line\n")
        written.clear()
        surface.render(force=True)
        assert "│" not in "".join(written)
    finally:
        surface.stop(print_final=False)


def test_scrollbar_auto_shows_thumb_when_overflowing() -> None:
    written: list[str] = []
    surface = _surface(write=written.append)
    surface.start()
    try:
        for index in range(40):
            surface.write_transcript(f"row {index}\n")
        written.clear()
        surface.render(force=True)
        frame = "".join(written)
        assert "│" in frame
        assert "\x1b[7m│\x1b[27m" in frame, "滑块必须可辨识"
    finally:
        surface.stop(print_final=False)


def test_scrollbar_hidden_and_always() -> None:
    for setting, expect in (("hidden", False), ("always", True)):
        written: list[str] = []
        surface = _surface(write=written.append, scrollbar=setting)
        surface.start()
        try:
            surface.write_transcript("one line\n")
            written.clear()
            surface.render(force=True)
            assert ("│" in "".join(written)) is expect, setting
        finally:
            surface.stop(print_final=False)


def test_scrollbar_keeps_content_within_width() -> None:
    surface = _surface(scrollbar="always")
    surface.start()
    try:
        surface.write_transcript("x" * 200 + "\n")
        surface.render(force=True)
        screen = surface._render_content(surface._viewport_width)[0]
        for line in screen:
            assert len(strip_ansi(line)) <= surface._viewport_width
    finally:
        surface.stop(print_final=False)


# ---- 退出输出 -------------------------------------------------------------

def test_exit_output_transcript_dumps_conversation() -> None:
    written: list[str] = []
    surface = _surface(write=written.append, exit_output="transcript")
    surface.start()
    surface.write_transcript("kept line\n")
    surface.stop(print_final=True)
    assert "kept line" in "".join(written)


def test_exit_output_resume_hint_prints_one_line() -> None:
    written: list[str] = []
    surface = _surface(write=written.append, exit_output="resume-hint")
    surface.start()
    surface.write_transcript("long conversation body\n" * 5)
    surface.exit_hint = "会话已保存：krelcode --resume abc123"
    surface.stop(print_final=True)
    frame = "".join(written)
    tail = frame.split("\x1b[?1049l", 1)[-1]
    assert "krelcode --resume abc123" in tail
    assert "long conversation body" not in tail


def test_unknown_settings_fall_back_safely() -> None:
    surface = _surface(scrollbar="weird", exit_output="weird")
    assert surface.scrollbar == "auto"
    assert surface.exit_output == "transcript"


# ---- 键位路由（编辑器 → 转写区） -----------------------------------------

def test_editor_routes_fullscreen_keys() -> None:
    """Ctrl+F 开搜索、搜索态下字符进查询、Enter 下一个、Esc 关闭。"""
    from krelcode.interfaces.ui.repl_primitives import TerminalLineEditor

    routed: list[str] = []
    surface = _surface()
    surface.start()
    try:
        editor = TerminalLineEditor(
            prompt=None,  # type: ignore[arg-type]
            suggest=lambda text: [],
            on_viewport_key=lambda key: (
                routed.append(key) or surface.handle_viewport_key(key)),
            viewport_search_active=(lambda: surface.search.active),
        )
        # 编辑器里的路由是纯函数式的：直接验证映射表与搜索态判定
        assert editor.viewport_key_for(b"[5~") == "pageup"
        assert editor.viewport_key_for(b"[H") == "home"
        assert editor.viewport_key_for(b"[F") == "end"
        assert editor.viewport_key_for(b"[5;2~") == "pageup"
        assert editor.viewport_key_for(b"[1;6A") == "prompt-prev"
        assert editor.viewport_key_for(b"[1;6B") == "prompt-next"
        assert editor.viewport_key_for(b"[70;6u") == "search"
        assert editor.search_active() is False
        surface.begin_search()
        assert editor.search_active() is True
        assert editor.route_viewport("search-text:x") is True
        assert routed[-1] == "search-text:x"
    finally:
        surface.stop(print_final=False)


def test_command_output_uses_overlay_not_transcript() -> None:
    """命令输出是临时视图（overlay），不得写进会话记录。"""
    from krelcode.interfaces.ui.tui.command_overlays import build_command_overlay

    class _Result:
        output = ("编排上限: 4", "事件投递: 16")

    overlay = build_command_overlay(
        "/status", _Result(),
        model_switch=None, current_model="", controller=None,
        emit=lambda text: None, refresh=lambda: None,
        render_overlay=lambda: None,
    )
    assert overlay is not None, "任何有输出的命令都应给出 overlay"
    assert getattr(overlay, "id", "") == "cmd:/status"
    assert "编排上限: 4" in overlay.lines


def test_native_mode_command_output_stays_ephemeral() -> None:
    """原生模式：命令输出进输入区上方面板，不写会话记录，提交后清除。"""
    from krelcode.interfaces.ui.terminal_presenter import TerminalPresenter

    class _Prompt:
        enabled = True

        def __init__(self) -> None:
            self.panels: tuple[str, ...] = ()

        def set_panels(self, lines) -> None:  # noqa: ANN001 - 测试替身
            self.panels = tuple(lines)

    presenter = object.__new__(TerminalPresenter)
    presenter.alt_screen = None
    presenter.prompt = _Prompt()
    presenter._ephemeral_panels = ()
    presenter.state = None  # refresh_panels 在无状态时直接返回
    presenter.processor = None
    presenter.controller = None
    presenter.runner = None
    shown = presenter.show_command_output(("编排上限: 4", "事件投递: 16"))
    assert shown is True
    assert presenter.prompt.panels == ("编排上限: 4", "事件投递: 16")
    assert presenter._ephemeral_panels
    presenter._clear_command_output()
    assert presenter._ephemeral_panels == ()


def test_fullscreen_command_output_uses_overlay_not_panel() -> None:
    from krelcode.interfaces.ui.terminal_presenter import TerminalPresenter

    presenter = object.__new__(TerminalPresenter)
    presenter.alt_screen = object()  # 全屏模式由 overlay 负责
    presenter.prompt = object()
    assert presenter.show_command_output(("x",)) is False


def test_long_command_output_is_capped_in_panel() -> None:
    from krelcode.interfaces.ui.terminal_presenter import TerminalPresenter

    class _Prompt:
        enabled = True

        def __init__(self) -> None:
            self.panels: tuple[str, ...] = ()

        def set_panels(self, lines) -> None:  # noqa: ANN001 - 测试替身
            self.panels = tuple(lines)

    presenter = object.__new__(TerminalPresenter)
    presenter.alt_screen = None
    presenter.prompt = _Prompt()
    presenter._ephemeral_panels = ()
    lines = tuple(f"line {index}" for index in range(40))
    assert presenter.show_command_output(lines) is True
    assert len(presenter.prompt.panels) == TerminalPresenter.COMMAND_PANEL_MAX_ROWS + 1
    assert "另有" in presenter.prompt.panels[-1]


def test_ctrl_t_toggles_all_thinking_blocks() -> None:
    """pi 的 app.thinking.toggle：Ctrl+T 折叠/展开推理块。"""
    from krelcode.interfaces.ui.tui.viewport_keys import VIEWPORT_KEYS

    assert VIEWPORT_KEYS[b"\x14"] == "toggle-thinking"
    surface = _surface()
    surface.start()
    try:
        surface.set_input("", visible=True)
        surface.begin_thinking_turn()
        surface.append_thinking_delta("第一段推理")
        surface.write_transcript("✻ Thinking\n")
        surface.mark_thinking()
        assert "第一段推理" not in "\n".join(surface._content_lines())
        assert surface.handle_viewport_key("toggle-thinking") is True
        assert "第一段推理" in "\n".join(surface._content_lines())
        assert surface.handle_viewport_key("toggle-thinking") is True
        assert "第一段推理" not in "\n".join(surface._content_lines())
    finally:
        surface.stop(print_final=False)


def test_thinking_live_line_matches_pi() -> None:
    from krelcode.interfaces.ui.render import THINKING_LIVE

    assert THINKING_LIVE == "Thinking..."


# ---- 缩放 ----------------------------------------------------------------


def test_resize_forces_a_full_repaint(monkeypatch) -> None:
    """终端改列宽后旧帧行宽全部失效：必须整屏重画，不能留着错位残行。"""
    wrote: list[str] = []
    surface = _surface(write=wrote.append)
    surface.start()
    try:
        for index in range(8):
            surface.write_transcript(f"row {index}\n")
        surface.render(force=True)
        assert surface._painted_rows, "首帧应当记录已画行"
        # 变窄：下一帧必须走整屏重画（CLEAR_SCREEN），而不是按行 diff
        monkeypatch.setattr(
            "shutil.get_terminal_size",
            lambda *_a, **_k: os.terminal_size((20, 8)),
        )
        wrote.clear()
        surface.render()
        painted = "".join(wrote)
        assert "\x1b[2J" in painted or "\x1b[H" in painted, painted[:200]
        assert surface._last_columns == 20
    finally:
        surface.stop(print_final=False)

def test_tool_output_block_expands_and_collapses_by_mouse_click() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.set_input("❯ ", visible=True)
        renderer = StreamRenderer(
            write=surface.write_transcript,
            color=False,
            on_tool_block=surface.add_tool_block,
            tool_lines_clickable=True,
        )
        renderer.set_tool_output_toggler(surface.toggle_tool_output)
        surface.set_click_handler(
            lambda kind, value: (
                kind == "tool" and renderer.expand_tool_output(value)))
        call = ToolCall("c1", "read_file", {"path": "a.py"})
        content = "\n".join(f"line {index}" for index in range(12))
        renderer(ToolCallStarted(call))
        renderer(ToolCallCompleted(call, content, False))
        surface.render(force=True)
        collapsed = "\n".join(surface._content_lines())
        assert "点击展开" in "".join(collapsed.split())
        assert "⏺ read_file" not in collapsed
        assert "line 0" not in collapsed
        assert "line 11" not in collapsed
        assert renderer.tool_outputs[0].expanded is False

        # 点击块的任意一行都应切换展开并保留可再次点击
        lines, clicks = surface._render_content(40)
        top = surface.scroll_top
        click_row = next(
            row for row, target in clicks.items()
            if target == ("tool", "1")
            and top <= row < top + surface._viewport_height)
        y = click_row - top + 1
        assert surface.handle_mouse(MouseEvent(0, 2, y, True))
        assert surface.handle_mouse(MouseEvent(0, 2, y, False))
        expanded = "\n".join(surface._content_lines())
        assert "点击折叠" in "".join(expanded.split())
        assert "line 11" in expanded
        assert "Arguments" not in expanded
        assert "Tool output #" not in expanded
        assert renderer.tool_outputs[0].expanded is True

        assert surface.handle_mouse(MouseEvent(0, 2, y, True))
        assert surface.handle_mouse(MouseEvent(0, 2, y, False))
        collapsed_again = "\n".join(surface._content_lines())
        assert "点击展开" in "".join(collapsed_again.split())
        assert "line 11" not in collapsed_again
        assert renderer.tool_outputs[0].expanded is False
    finally:
        surface.stop(print_final=False)



def test_mouse_wheel_scroll_keeps_input_and_status_at_bottom() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.set_input("❯ hi", visible=True)
        surface.set_status("状态栏")
        for index in range(30):
            surface.write_transcript(f"row {index}\n")
        surface.render(force=True)
        for button in (64, 65, 64, 65):
            assert surface.handle_mouse(
                MouseEvent(button=button, x=2, y=3, pressed=True))
            rows = surface._painted_rows or []
            assert len(rows) == 10
            assert "状态栏" in rows[-1]
            assert "❯ hi" in rows[-3]
    finally:
        surface.stop(print_final=False)
