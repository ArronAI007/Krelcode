"""全屏页的复制与流式渲染（对齐 pi：拖动上报、选中即复制、帧合并）。

回归背景：鼠标上报只开了 1000（点击）——终端永远不上报拖动，
选区建立不起来，而全屏模式已经接管了原生选择，于是"页面完全不能复制"。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time

import pytest

from krelcode.interfaces.ui.alt_screen import AltScreenSurface, strip_ansi
from krelcode.interfaces.ui.tui.components import LineCache, Transcript
from krelcode.interfaces.ui.tui.mouse import MOUSE_DISABLE, MOUSE_ENABLE, MouseEvent


def _surface(*, size=(20, 6), clipboard=None, write=None):
    return AltScreenSurface(
        write=write or (lambda text: None),
        clipboard=clipboard or (lambda text: True),
        color=False,
    )


@pytest.fixture(autouse=True)
def _fixed_size(monkeypatch):
    monkeypatch.setattr(
        "shutil.get_terminal_size",
        lambda *_a, **_k: os.terminal_size((40, 12)),
    )


def test_mouse_enable_reports_drag_motion() -> None:
    """1002 = 按键拖动：没有它就没有拖选，也就没有应用内复制。"""
    assert "\x1b[?1002h" in MOUSE_ENABLE
    assert "\x1b[?1006h" in MOUSE_ENABLE
    # 关闭顺序：先关编码，再关跟踪；三项都要关，否则退出后终端失去原生选择
    assert MOUSE_DISABLE.index("1006l") < MOUSE_DISABLE.index("1002l")
    assert "\x1b[?1002l" in MOUSE_DISABLE
    assert "\x1b[?1000l" in MOUSE_DISABLE


def test_alt_screen_uses_the_shared_mouse_mode() -> None:
    output: list[str] = []
    surface = _surface(write=output.append)
    surface.start()
    surface.stop(print_final=False)
    rendered = "".join(output)
    assert "\x1b[?1002h" in rendered
    assert "\x1b[?1002l" in rendered


def test_drag_select_copies_and_reports_notice() -> None:
    copied: list[str] = []
    surface = _surface(clipboard=lambda text: copied.append(text) or True)
    surface.start()
    try:
        surface.set_input("", visible=True)
        for index in range(6):
            surface.write_transcript(f"row {index} alpha beta\n")
        surface.render(force=True)
        top = surface.scroll_top
        assert surface.handle_mouse(MouseEvent(0, 1, 1, True))
        assert surface.handle_mouse(MouseEvent(32, 6, 2, True))
        assert surface.selection.dragged
        assert surface.handle_mouse(MouseEvent(0, 6, 2, False))
        assert surface.flush_clipboard()
        assert copied, "拖动结束后必须已复制"
        assert "row" in copied[0]
        bottom = "\n".join(surface._bottom_lines(40))
        assert "已复制" in bottom, "复制要有可见反馈（不写进会话记录）"
        assert "已复制" not in "\n".join(surface.transcript)
    finally:
        surface.stop(print_final=False)


def test_notice_clears_on_next_input() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.set_input("", visible=True)
        surface.notice("已复制 2 行")
        assert "已复制" in "\n".join(surface._bottom_lines(40))
        surface.set_input("h")
        assert "已复制" not in "\n".join(surface._bottom_lines(40))
    finally:
        surface.stop(print_final=False)


def test_click_without_drag_does_not_copy() -> None:
    copied: list[str] = []
    surface = _surface(clipboard=lambda text: copied.append(text) or True)
    surface.start()
    try:
        surface.write_transcript("row 0\nrow 1\n")
        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(0, 1, 1, False))
        assert copied == []
    finally:
        surface.stop(print_final=False)


def test_double_click_selects_word_and_triple_click_selects_line() -> None:
    copied: list[str] = []
    surface = _surface(clipboard=lambda text: copied.append(text) or True)
    now = [100.0]
    surface.mouse.clock = lambda: now[0]
    surface.start()
    try:
        surface.set_input("", visible=True)
        surface.write_transcript("alpha beta gamma\n")
        surface.render(force=True)

        for _ in range(2):
            assert surface.handle_mouse(MouseEvent(0, 8, 1, True))
            assert surface.handle_mouse(MouseEvent(0, 8, 1, False))
            now[0] += 0.1
        assert surface.flush_clipboard()
        assert copied[-1] == "beta"

        assert surface.handle_mouse(MouseEvent(0, 8, 1, True))
        assert surface.handle_mouse(MouseEvent(0, 8, 1, False))
        assert surface.flush_clipboard()
        assert copied[-1] == "alpha beta gamma"
    finally:
        surface.stop(print_final=False)


def test_selection_auto_scroll_moves_focus_without_clearing_selection(
    monkeypatch,
) -> None:
    timers = []

    class FakeTimer:
        def __init__(self, interval, callback):
            self.interval = interval
            self.callback = callback
            self.daemon = False
            self.cancelled = False
            timers.append(self)

        def start(self):
            return None

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(
        "krelcode.interfaces.ui.tui.selection_autoscroll.threading.Timer", FakeTimer)
    surface = _surface()
    surface.start()
    try:
        surface.set_input("", visible=True)
        for index in range(30):
            surface.write_transcript(f"row {index}\n")
        surface.viewport.scroll_to(5)
        surface.render(force=True)
        before = surface.scroll_top
        assert surface.handle_mouse(MouseEvent(0, 1, 1, True))
        assert surface.handle_mouse(MouseEvent(
            32, 1, surface._viewport_height, True))
        assert timers and timers[-1].interval == 0.05

        timers[-1].callback()
        assert surface.scroll_top == before + 1
        assert surface.selection.active

        assert surface.handle_mouse(MouseEvent(
            0, 1, surface._viewport_height, False))
        assert timers[-1].cancelled
    finally:
        surface.stop(print_final=False)


def test_drag_refresh_updates_highlight_with_delta_frame() -> None:
    output: list[str] = []
    surface = _surface(write=output.append)
    surface.start()
    try:
        surface.set_input("", visible=True)
        for index in range(6):
            surface.write_transcript(f"row {index} alpha beta\n")
        surface.render(force=True)
        output.clear()

        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(32, 10, 4, True))

        frame = "".join(output)
        assert frame, "拖动必须立即刷新选区"
        assert "\x1b[7m" in frame
        assert "\x1b[2J" not in frame
    finally:
        surface.stop(print_final=False)


def test_copy_shows_pending_before_background_clipboard_finishes() -> None:
    started = threading.Event()
    release = threading.Event()
    copied: list[str] = []

    def clipboard(text: str) -> bool:
        started.set()
        release.wait(1)
        copied.append(text)
        return True

    surface = _surface(clipboard=clipboard)

    async def scenario() -> None:
        surface.start()
        try:
            surface.set_input("", visible=True)
            for index in range(6):
                surface.write_transcript(f"row {index} alpha beta\n")
            surface.render(force=True)
            surface.handle_mouse(MouseEvent(0, 1, 1, True))
            surface.handle_mouse(MouseEvent(32, 10, 4, True))
            before = time.perf_counter()
            surface.handle_mouse(MouseEvent(0, 10, 4, False))
            assert time.perf_counter() - before < 0.5
            assert await asyncio.to_thread(started.wait, 1)
            assert "复制中" in "\n".join(surface._bottom_lines(40))
            assert copied == []

            release.set()
            assert await asyncio.to_thread(surface.flush_clipboard, 1)
            await asyncio.sleep(0)
            assert copied
            assert "已复制" in "\n".join(surface._bottom_lines(40))
        finally:
            release.set()
            surface.stop(print_final=False)

    asyncio.run(scenario())


def test_clipboard_failure_is_reported_after_osc52_fallback() -> None:
    surface = _surface(clipboard=lambda _text: (_ for _ in ()).throw(RuntimeError()))
    surface.start()
    try:
        surface.set_input("", visible=True)
        surface.write_transcript("row 0\nrow 1\n")
        surface.render(force=True)
        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(32, 10, 2, True))
        surface.handle_mouse(MouseEvent(0, 10, 2, False))
        assert surface.flush_clipboard()
        notice = "\n".join(surface._bottom_lines(40))
        assert "OSC 52" in notice
        assert "系统剪贴板不可用" in notice
    finally:
        surface.stop(print_final=False)


def test_line_cache_matches_uncached_render() -> None:
    rows = ["plain line", "另一个中文行 ×" * 3, "", "x" * 200]
    plain, _ = Transcript(rows, {}, {}).render(20)
    cache = LineCache()
    cached, _ = Transcript(rows, {}, {}, lines=cache).render(20)
    assert cached == plain
    again, _ = Transcript(rows, {}, {}, lines=cache).render(20)
    assert again == plain
    assert cache.hits >= len(rows), "第二次渲染必须命中缓存"


def test_line_cache_invalidates_on_width_and_content_change(monkeypatch) -> None:
    rows = ["abcdefghij"]
    cache = LineCache()
    Transcript(rows, {}, {}, lines=cache).render(5)
    first = cache.misses
    Transcript(rows, {}, {}, lines=cache).render(8)
    assert cache.misses > first, "宽度变化必须重新换行"
    changed = ["abcdefghij changed"]
    Transcript(changed, {}, {}, lines=cache).render(8)
    assert cache.misses > first + 1, "行内容变化必须重新换行"


def test_frame_throttle_coalesces_burst_in_event_loop() -> None:
    output: list[str] = []
    surface = _surface(write=output.append)

    async def burst() -> None:
        surface.start()
        try:
            output.clear()
            for index in range(20):
                surface.write_transcript(f"chunk {index}\n")
            frames = len(output)
            surface.flush()
            return frames
        finally:
            surface.stop(print_final=False)

    frames = asyncio.run(burst())
    # 一帧（start 后节流窗口内的写入被合并）+ 尾帧
    assert frames <= 2, f"突发写入不得逐条重绘，实际 {frames} 帧"
    assert "\n".join(surface.transcript).endswith("chunk 19") or any(
        "chunk 19" in item for item in surface.transcript)


def test_sync_render_never_throttles() -> None:
    """没有事件循环时（测试/一次性渲染）必须立即出帧。"""
    output: list[str] = []
    surface = _surface(write=output.append)
    surface.start()
    try:
        output.clear()
        surface.write_transcript("hello\n")
        assert output, "同步路径必须立刻渲染"
    finally:
        surface.stop(print_final=False)


def test_input_render_preempts_stream_frame_throttle() -> None:
    output: list[str] = []
    surface = _surface(write=output.append)

    async def scenario() -> str:
        surface.start()
        try:
            surface.set_input("", visible=True)
            output.clear()
            surface.set_input("x", visible=True)
            assert output, "输入必须立即出帧"
            return "".join(output)
        finally:
            surface.stop(print_final=False)

    rendered = asyncio.run(scenario())
    assert "\x1b[2J" not in rendered


def test_flush_is_idempotent() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.write_transcript("line\n")
        surface.flush()
        surface.flush()
        assert surface.active
    finally:
        surface.stop(print_final=False)


def test_render_interval_is_bounded() -> None:
    assert 0 < AltScreenSurface.FRAME_INTERVAL_SECONDS <= 1 / 30
    assert time.monotonic() > 0


def test_selection_stays_visible_after_copy() -> None:
    """复制后黑色反显选区必须保留（用户要看得见自己选了什么）。"""
    copied: list[str] = []
    surface = _surface(clipboard=lambda text: copied.append(text) or True)
    surface.start()
    try:
        surface.set_input("", visible=True)
        for index in range(6):
            surface.write_transcript(f"row {index} text\n")
        surface.render(force=True)
        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(32, 6, 2, True))
        surface.handle_mouse(MouseEvent(0, 6, 2, False))
        assert surface.flush_clipboard()
        assert copied
        assert surface.selection.active, "复制后选区不能被清掉"
        assert surface.selection.anchor is not None
        # 反显仍然出现在渲染结果里
        screen = "".join(surface.render(force=True) or "")
        lines = surface.viewport.visible()
        assert any("\x1b[7m" in surface._selection_line(
            line, surface.viewport.top + index, 40)
            for index, line in enumerate(lines))
    finally:
        surface.stop(print_final=False)


def test_typing_or_scrolling_clears_selection() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.set_input("", visible=True)
        for index in range(6):
            surface.write_transcript(f"row {index}\n")
        surface.render(force=True)
        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(32, 5, 2, True))
        surface.handle_mouse(MouseEvent(0, 5, 2, False))
        assert surface.selection.active
        surface.set_input("x", visible=True)
        assert not surface.selection.active, "开始输入应清除选区"
        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(32, 5, 2, True))
        surface.handle_mouse(MouseEvent(0, 5, 2, False))
        assert surface.selection.active
        surface.scroll_by(-1)
        assert not surface.selection.active, "滚动应清除选区"
    finally:
        surface.stop(print_final=False)


# ---- pi 的选区渲染语义 -----------------------------------------------------

def test_highlight_survives_inline_colors() -> None:
    """选区内每个 SGR 之后都要重新进入反显（pi applySelectionHighlight）。"""
    from krelcode.interfaces.ui.tui.text import apply_selection_highlight

    painted = "\x1b[31m红\x1b[0m字"
    rendered = apply_selection_highlight(painted)
    assert rendered.startswith("\x1b[7m")
    assert rendered.endswith("\x1b[27m")
    # 每个以 m 结尾的 SGR 之后都重新进入反显
    assert rendered.count("\x1b[7m") == 1 + painted.count("\x1b[31m") + painted.count("\x1b[0m")


def test_selection_keeps_colors_and_snaps_wide_chars() -> None:
    from krelcode.interfaces.ui.tui.text import split_ansi_columns, strip_ansi

    line = "\x1b[1m粗体\x1b[22m 普通\x1b[31m红\x1b[0m尾"
    before, selected, after = split_ansi_columns(line, 8, 12)
    assert strip_ansi(before) == "粗体 普"
    assert strip_ansi(selected) == "通红尾"[:3]
    assert strip_ansi(after) == ""
    # 宽字符不会被切半：从一个汉字的中间开始选，整字进入选区
    before2, selected2, after2 = split_ansi_columns("中文测试", 1, 5)
    assert strip_ansi(before2) == ""
    assert strip_ansi(selected2) == "中文测"
    assert strip_ansi(after2) == "试"


def test_selection_line_keeps_colors_outside_selection() -> None:
    from krelcode.interfaces.ui.tui.text import strip_ansi

    surface = _surface()
    surface.start()
    try:
        surface.set_input("", visible=True)
        surface.write_transcript("\x1b[31mred part\x1b[0m and plain tail\n")
        surface.render(force=True)
        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(32, 10, 1, True))
        surface.handle_mouse(MouseEvent(0, 10, 1, False))
        line = surface._selection_line(
            "\x1b[31mred part\x1b[0m and plain tail", 0, 60)
        assert "\x1b[7m" in line, "选中部分必须反显"
        assert strip_ansi(line).rstrip() == "red part and plain tail"
    finally:
        surface.stop(print_final=False)


def test_copied_text_trims_trailing_padding() -> None:
    copied: list[str] = []
    surface = _surface(clipboard=lambda text: copied.append(text) or True)
    surface.start()
    try:
        for index in range(4):
            surface.write_transcript(f"row {index}\n")
        surface.render(force=True)
        surface.handle_mouse(MouseEvent(0, 1, 1, True))
        surface.handle_mouse(MouseEvent(32, 39, 2, True))
        surface.handle_mouse(MouseEvent(0, 39, 2, False))
        assert surface.flush_clipboard()
        assert copied
        assert all(not line.endswith(" ") for line in copied[0].split("\n"))
    finally:
        surface.stop(print_final=False)


# ---- 流式不闪：只重画变化的行（pi 的差量重绘） ----------------------------

def test_streaming_repaints_only_changed_rows() -> None:
    """流式期间不得整屏清除；每帧只重画变化的行（闪烁来源是 CLEAR_SCREEN）。"""
    frames: list[str] = []
    surface = _surface(write=frames.append)
    surface.start()
    try:
        surface.set_input("", visible=True)
        for index in range(5):
            surface.write_transcript(f"history {index}\n")
        surface.render(force=True)      # 先稳定下来（整屏一次）
        frames.clear()
        for index in range(5):
            surface.write_transcript(f"streamed {index}\n")
        body = "".join(frames)
        assert "\x1b[2J" not in body, "流式帧不得整屏清除"
        repaints = [frame.count("\x1b[K") for frame in frames]
        # 触底滚动那一帧会整体位移（正常）；其余帧只重画 1~2 行
        incremental = [count for count in repaints if count <= 2]
        assert len(incremental) >= len(repaints) - 1, f"重画行数: {repaints}"
    finally:
        surface.stop(print_final=False)


def test_unchanged_frame_does_not_repaint_rows() -> None:
    frames: list[str] = []
    surface = _surface(write=frames.append)
    surface.start()
    try:
        surface.set_input("", visible=True)
        surface.write_transcript("stable\n")
        surface.render(force=True)
        frames.clear()
        surface.render(force=False)
        assert all("\x1b[K" not in frame for frame in frames)
    finally:
        surface.stop(print_final=False)


def test_force_repaints_whole_screen() -> None:
    frames: list[str] = []
    surface = _surface(write=frames.append)
    surface.start()
    try:
        surface.set_input("", visible=True)
        surface.write_transcript("line\n")
        frames.clear()
        surface.render(force=True)
        assert "\x1b[2J" in frames[-1], "force = 整屏重绘（尺寸变化/重进全屏）"
    finally:
        surface.stop(print_final=False)


# ---- 滚动性能：内容渲染必须命中缓存（不再整段重渲染） ----------------------

def test_scrolling_reuses_rendered_content(monkeypatch) -> None:
    """滚轮/翻页只改视口：内容渲染命中缓存，不随历史长度变慢。"""
    import krelcode.interfaces.ui.tui.components as components

    calls = {"render": 0}
    original = components.Transcript.render

    def counting(self, width):
        calls["render"] += 1
        return original(self, width)

    monkeypatch.setattr(components.Transcript, "render", counting)
    surface = _surface()
    surface.start()
    try:
        surface.set_input("", visible=True)
        for index in range(500):
            surface.write_transcript(f"历史第 {index} 行内容\n")
        surface.render(force=True)
        calls["render"] = 0
        for _ in range(20):
            surface.handle_mouse(MouseEvent(64, 1, 1, True))
        for _ in range(10):
            surface.handle_viewport_key("pageup")
        assert calls["render"] == 0, "滚动不得重渲染内容"
    finally:
        surface.stop(print_final=False)


def test_content_cache_invalidated_by_new_output() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.set_input("", visible=True)
        surface.write_transcript("first\n")
        surface.render(force=True)
        surface.write_transcript("second\n")
        surface.render(force=True)
        assert "second" in "\n".join(surface.viewport.content)
    finally:
        surface.stop(print_final=False)


def test_display_width_matches_east_asian_semantics() -> None:
    """宽度计算改成缓存后，口径不能漂移（CJK/emoji 仍是 2 列）。"""
    import unicodedata

    from krelcode.interfaces.ui.prompt_writer import _display_width

    for ch in "a中あ한，😀ＡＺ":
        expected = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        assert _display_width(ch) == expected, ch
    assert _display_width("\x1b[31m红色\x1b[0m") == 4


def test_input_box_is_always_the_bottom_block() -> None:
    """输入框固定在 dock 主体；补全与状态像 pi 一样在其下方展开。"""
    from krelcode.interfaces.ui.input_view import build_bottom_lines
    from krelcode.interfaces.ui.tui.text import strip_ansi

    lines, window = build_bottom_lines(
        text="typed text", cursor_row=0, cursor_column=10,
        panels=("panel A", "panel B"), status="status bar",
        suggestions=("suggestion",), columns=30, rows=20,
        color=False, visible=True,
    )
    plain = [strip_ansi(line) for line in lines]
    input_row = next(
        index for index, line in enumerate(plain)
        if line.startswith("typed text")
    )
    assert input_row == window.top_index
    assert plain[input_row - 1].startswith("─")
    assert plain[input_row + 1].startswith("─")
    assert plain.index("panel A") < input_row
    assert plain.index("suggestion") > input_row + 1
    assert plain.index("  status bar") > plain.index("suggestion")
    assert "\x1b[7m \x1b[27m" in lines[input_row]


def test_slash_menu_is_capped_like_pi() -> None:
    from krelcode.interfaces.ui.input_view import build_bottom_lines

    lines, _window = build_bottom_lines(
        text="❯ /", cursor_row=0, panels=(), status="",
        suggestions=tuple(f"/cmd{index}" for index in range(9)),
        columns=40, rows=24, color=False, visible=True,
    )
    shown = [line for line in lines if "/cmd" in line]
    assert len(shown) == 5


def test_wrapped_input_continuations_hang_under_prompt() -> None:
    from krelcode.interfaces.ui.input_view import build_bottom_lines
    from krelcode.interfaces.ui.tui.text import strip_ansi

    lines, window = build_bottom_lines(
        text="❯ hello world again",
        cursor_row=0,
        cursor_column=len("❯ hello world again"),
        panels=(),
        status="",
        suggestions=(),
        columns=12,
        rows=20,
        color=False,
        visible=True,
    )
    plain = [strip_ansi(line) for line in lines]
    start = plain.index(next(line for line in plain if line.startswith("❯")))
    assert [line.rstrip() for line in plain[start:start + 3]] == [
        "❯ hello", "  world", "  again",
    ]
    assert window.cursor_offset == 2
    assert window.cursor_column == 7


def test_ansi_prompt_keeps_cursor_after_first_character() -> None:
    from krelcode.interfaces.ui.input_view import build_input_window

    window = build_input_window(
        "\x1b[36m❯ \x1b[0m你",
        0,
        max_rows=5,
        cursor_column=4,
        columns=40,
    )
    assert window.lines == ("❯ 你",)
    assert window.cursor_column == 4


def test_input_cursor_tracks_dock_layout() -> None:
    surface = _surface()
    surface.start()
    try:
        surface.set_panels(("panel",))
        surface.set_status("status")
        surface.set_input("abc", visible=True)
        surface.render(force=True)
        dock = surface._bottom_lines(40)
        plain = [strip_ansi(line) for line in dock]
        assert plain[surface._input_window.top_index].startswith("abc")
        assert surface._input_cursor_screen_row() == surface._input_window.top_index
    finally:
        surface.stop(print_final=False)
