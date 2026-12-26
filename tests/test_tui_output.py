"""TUI 输出通路：横幅/提示必须进入 viewport，而不是直写 stdout。

全屏模式下屏幕归 `AltScreenSurface` 所有。任何绕过它直接写 stdout 的输出都会留下
残影（横幅曾被打印成双倍行距、不可滚动、且与状态行内容重复）。这些测试把"单一输出
通路"和"横幅不重复状态行信息"钉住。
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from krelcode.interfaces.ui import repl_surface
from krelcode.interfaces.ui.repl_surface import print_banner


def _loop(workspace: Path) -> SimpleNamespace:
    return SimpleNamespace(
        llm=SimpleNamespace(name="mock", model="mock-model"),
        tool_context=SimpleNamespace(workspace_root=workspace),
    )


def _banner_lines(
    workspace: Path, size=(100, 40), color=False,
    webui_url: str | None = None,
) -> list[str]:
    lines: list[str] = []
    with mock.patch.object(
        repl_surface.shutil,
        "get_terminal_size",
        lambda _fallback=None, s=size: os.terminal_size(s),
    ):
        print_banner(
            _loop(workspace),
            ["grep", "run_command"],
            session_path="/tmp/demo-session.jsonl",
            webui_url=webui_url,
            write=lines.append,
            color=color,
        )
    return lines


def test_banner_does_not_repeat_status_line_facts(tmp_path: Path) -> None:
    """model 与 workspace 常驻状态行，横幅不再重复（省下的行留给回答）。"""
    text = "\n".join(_banner_lines(
        tmp_path, webui_url="http://127.0.0.1:8765"))

    assert "provider" in text and "mock-model" in text
    assert "session" in text and "demo-session" in text
    assert "webui" in text and "127.0.0.1:8765" in text
    assert "tools" not in text
    assert "sandbox" not in text
    assert "workspace " not in text


def test_banner_stays_compact_on_short_terminals(tmp_path: Path) -> None:
    tall = _banner_lines(tmp_path, size=(100, 40))
    short = _banner_lines(tmp_path, size=(100, 18))

    assert any("██╗" in line for line in tall)
    assert len(tall) > len(short)
    assert any("✻ Krelcode v0." in line for line in short)
    assert not any("██" in line for line in short)
    assert len(short) <= 10


def test_presenter_routes_banner_into_the_viewport(monkeypatch) -> None:
    """全屏模式：横幅必须进 transcript，不能写 stdout。"""
    from krelcode.interfaces.ui import terminal_presenter

    written: list[str] = []
    monkeypatch.setattr(
        terminal_presenter, "_stdout_write", written.append)

    presenter = _fake_presenter(terminal_presenter)
    presenter.show_banner()

    transcript = presenter.alt_screen.transcript
    assert any("██╗" in line or "Krelcode" in line for line in transcript)
    assert written == []          # stdout 未被绕过
    assert presenter.alt_screen._last_render  # 立即重绘过


def test_presenter_routes_notice_into_the_viewport(monkeypatch) -> None:
    from krelcode.interfaces.ui import terminal_presenter

    written: list[str] = []
    monkeypatch.setattr(
        terminal_presenter, "_stdout_write", written.append)
    presenter = _fake_presenter(terminal_presenter)

    presenter.notice("配置已重新加载")

    assert any("配置已重新加载" in line for line in presenter.alt_screen.transcript)
    assert written == []


def _fake_presenter(module):
    """构造一个只装了输出所需字段的 presenter（无真实 loop/controller）。"""
    workspace = Path("/tmp/tui-output")
    presenter = module.TerminalPresenter.__new__(module.TerminalPresenter)
    presenter.loop = SimpleNamespace(
        llm=SimpleNamespace(name="mock", model="mock-model"),
        tool_context=SimpleNamespace(
            workspace_root=workspace, sandbox=SimpleNamespace(backend="static", network=False)),
    )
    presenter.tool_names = ["grep"]
    presenter.session_path = "/tmp/demo-session.jsonl"
    presenter.webui_url = None
    presenter.use_color = False
    presenter.alt_screen = module.AltScreenSurface(color=False)
    presenter.redactor = lambda text: text
    presenter.state = None
    presenter.controller = None
    presenter.runner = None
    presenter.status_cache = ""
    presenter.last_status_draw = 0.0
    presenter.input_ready = None
    presenter._output_row_sequence = 0
    presenter.prompt = SimpleNamespace(suspend=lambda: None)
    presenter.alt_screen.start()
    return presenter


# -- 内容折行，不许截断 ------------------------------------------------------------------------
#
# 视口曾用 fit_line 把超宽行截成 "…"，长回答的剩余部分在界面上不可达。内容必须折行，
# 只有固定 dock（输入行/状态行）可以裁剪。

def test_wrap_line_is_cjk_aware() -> None:
    from krelcode.interfaces.ui.alt_screen import wrap_line

    rows = wrap_line("中文中文中文中文中文", 10)
    assert rows == ["中文中文中", "文中文中文"]
    assert all(len(r) * 2 <= 10 for r in rows)


def test_wrap_line_keeps_short_lines_untouched() -> None:
    from krelcode.interfaces.ui.alt_screen import wrap_line

    assert wrap_line("short", 40) == ["short"]
    assert wrap_line("", 40) == [""]


def test_viewport_wraps_instead_of_truncating(monkeypatch) -> None:
    from krelcode.interfaces.ui import alt_screen as module

    monkeypatch.setattr(
        module.shutil, "get_terminal_size",
        lambda _fallback=None: os.terminal_size((40, 12)),
    )
    surface = module.AltScreenSurface(color=False)
    surface.start()
    surface.write_transcript("长" * 80)

    content, _ = surface._render_content(40)

    assert len(content) == 4                    # 80 个全角字 / 40 列 = 4 行
    assert "".join(content) == "长" * 80        # 一个字都没丢
    assert not any("…" in line for line in content)


def test_clickable_anchor_follows_wrapped_rows(monkeypatch) -> None:
    from krelcode.interfaces.ui import alt_screen as module

    surface = module.AltScreenSurface(color=False)
    surface.start()
    surface.write_transcript("x" * 100 + "\nsecond")

    content, clicks = surface._render_content(40)

    assert len(content) > 2                      # 第一行被折成多行
    surface.mark_tool(1)                         # 标记逻辑行 1
    content, clicks = surface._render_content(40)
    assert clicks == {3: ("tool", "1")}          # 锚点落在"second"的实际行号上


def test_wrapped_continuation_aligns_under_the_marker() -> None:
    """带标记（⏺ / ❯）的行折行后，续行要与正文列对齐，而不是顶格。"""
    from krelcode.interfaces.ui.alt_screen import wrap_line

    rows = wrap_line("\x1b[36m⏺\x1b[0m " + "中文" * 18, 40)

    assert len(rows) == 2
    # 首行正文从第 2 列开始，续行也对齐到第 2 列
    from krelcode.interfaces.ui.tui.text import strip_ansi

    assert strip_ansi(rows[0])[:2] == "⏺ "
    assert strip_ansi(rows[1]).startswith("  文")
    assert "\x1b[36m" in rows[0], "折行不能丢掉首行样式"


def test_plain_paragraph_wraps_without_fake_indent() -> None:
    from krelcode.interfaces.ui.alt_screen import wrap_line

    rows = wrap_line("x" * 60, 30)

    assert rows == ["x" * 30, "x" * 30]


# -- CRLF 末端：提交后不许再插一个空行 ---------------------------------------------------------
#
# Enter 在本编辑器里是 CR、Ctrl-J 是 LF（见 repl_primitives 的 ICRNL 注释）。粘贴以
# CRLF 结尾的文本、或某个终端/包装层重新打开 ICRNL 时，提交后还会剩下一个 LF——它会在
# 下一次输入里插入空行，看起来像"回车按了两次"。

def _editor():
    from krelcode.interfaces.ui.prompt_writer import PromptWriter
    from krelcode.interfaces.ui.repl_primitives import TerminalLineEditor

    return TerminalLineEditor(PromptWriter(enabled=False), lambda _text: [])


def test_crlf_tail_is_swallowed_after_submit() -> None:
    import os

    editor = _editor()
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"\nnext")
        editor._swallow_crlf_tail(read_fd)

        assert editor._read_one(read_fd) == b"n"      # "\n" 已被吞掉
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_swallow_keeps_a_real_next_character() -> None:
    import os

    editor = _editor()
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"x")
        editor._swallow_crlf_tail(read_fd)

        assert editor._read_one(read_fd) == b"x"      # 普通字符必须保留
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_swallow_handles_pending_input_buffer() -> None:
    editor = _editor()
    editor._pending_input = bytearray(b"\nbody")
    editor._swallow_crlf_tail(-1)                     # fd 不该被读

    assert editor._read_one(-1) == b"b"


def test_swallow_is_a_noop_without_pending_bytes() -> None:
    import os

    editor = _editor()
    read_fd, write_fd = os.pipe()
    try:
        editor._swallow_crlf_tail(read_fd)            # 没有数据：不应阻塞
        os.write(write_fd, b"z")
        assert editor._read_one(read_fd) == b"z"
    finally:
        os.close(read_fd)
        os.close(write_fd)


# -- 文件锁：等待而不是失败（高负载下的多写者） -------------------------------------------------

def test_file_lock_backoff_grows_and_caps(tmp_path) -> None:
    from krelcode.core.file_lock import InterProcessFileLock

    lock = InterProcessFileLock(tmp_path / "x.lock", poll_interval=0.05,
                                max_poll_interval=0.25)

    early = lock._backoff(0)
    later = lock._backoff(3)
    capped = lock._backoff(20)

    assert 0 < early <= 0.05
    assert early < later <= 0.25
    assert capped <= 0.25


def test_file_lock_default_timeout_is_load_tolerant(tmp_path) -> None:
    from krelcode.core.file_lock import InterProcessFileLock

    lock = InterProcessFileLock(tmp_path / "x.lock")

    assert lock.timeout >= 30.0        # 与 SQLite busy_timeout 对齐，别让负载变成错误


# -- 退出时不要把横幅刷回终端 ------------------------------------------------------------------
#
# `AltScreenSurface.stop(print_final=True)` 会把 transcript 回填到主屏幕（退出后仍可回看
# 对话）。但横幅属于"启动装饰"：`/exit` 之后又把 logo 打一遍是噪音。回填还要限长，
# 否则长会话会把 shell 刷满。

def test_exit_dump_skips_the_banner(monkeypatch) -> None:
    from krelcode.interfaces.ui import alt_screen as module

    written: list[str] = []
    surface = module.AltScreenSurface(color=False, write=written.append)
    surface.start()
    surface.write_transcript("  ██╗  ██╗ logo\n", header=True)
    surface.write_transcript("❯ 问题\n")
    surface.write_transcript("⏺ 回答\n")

    written.clear()                  # 只看 stop() 写出的字节
    surface.stop()

    dumped = "".join(written)
    assert "logo" not in dumped
    assert "❯ 问题" in dumped and "⏺ 回答" in dumped


def test_exit_dump_keeps_print_final_false_silent(monkeypatch) -> None:
    from krelcode.interfaces.ui import alt_screen as module

    written: list[str] = []
    surface = module.AltScreenSurface(color=False, write=written.append)
    surface.start()
    surface.write_transcript("❯ 问题\n")
    written.clear()

    surface.stop(print_final=False)

    assert "❯ 问题" not in "".join(written)


def test_exit_dump_is_capped_keeping_head_and_tail(monkeypatch) -> None:
    from krelcode.interfaces.ui import alt_screen as module

    monkeypatch.setattr(module.AltScreenSurface, "FINAL_DUMP_MAX_LINES", 8)
    written: list[str] = []
    surface = module.AltScreenSurface(color=False, write=written.append)
    surface.start()
    surface.write_transcript("".join(f"line-{i}\n" for i in range(20)))

    written.clear()                  # 只看 stop() 写出的字节
    surface.stop()

    dumped = "".join(written)
    assert "中间省略" in dumped
    assert "line-0" in dumped          # 用户问题/思考所在头部必须保留
    assert "line-19" in dumped
    assert "line-10" not in dumped


def test_presenter_banner_is_marked_as_header(monkeypatch) -> None:
    from krelcode.interfaces.ui import terminal_presenter

    presenter = _fake_presenter(terminal_presenter)
    presenter.show_banner()

    surface = presenter.alt_screen
    assert surface._header_rows                     # 横幅行被标记
    assert any("Krelcode" in line or "██" in line
               for index, line in enumerate(surface.transcript)
               if index in surface._header_rows)


def test_banner_shows_full_webui_url_without_ellipsis(tmp_path: Path) -> None:
    url = "http://127.0.0.1:8765/?token=" + "a" * 120
    text = "\n".join(_banner_lines(tmp_path, webui_url=url))
    assert url in text
    assert "…" not in next(line for line in text.splitlines() if "webui" in line)


def test_exit_dump_keeps_thinking_content_without_click_prompt(monkeypatch) -> None:
    from krelcode.interfaces.ui import alt_screen as module
    from krelcode.interfaces.ui.role_style import ROLE_ANSWER, ROLE_THINKING, ROLE_USER

    written: list[str] = []
    surface = module.AltScreenSurface(color=True, write=written.append)
    surface.start()
    surface.set_transcript_role(ROLE_USER)
    surface.write_transcript("❯ 问题\n")
    surface.set_transcript_role("")
    surface.begin_thinking_turn()
    surface.append_thinking_delta("需要先分析文件")
    surface.set_transcript_role(ROLE_THINKING)
    surface.write_transcript("✻ 模型思考完成 · 点击展开\n")
    surface.mark_thinking()
    surface.set_transcript_role("")
    surface.set_transcript_role(ROLE_ANSWER)
    surface.write_transcript("⏺ 回答\n")

    written.clear()
    surface.stop()

    dumped = "".join(written)
    assert "❯ 问题" in dumped
    assert "⏺ 回答" in dumped
    assert "需要先分析文件" in dumped
    assert "✻ Thinking" in dumped
    assert "模型思考完成" not in dumped
    assert "点击展开" not in dumped
    assert "\n\n\n" not in dumped
