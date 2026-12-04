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

from krelcode.ui import repl_surface
from krelcode.ui.repl_surface import print_banner


def _loop(workspace: Path) -> SimpleNamespace:
    return SimpleNamespace(
        llm=SimpleNamespace(name="mock", model="mock-model"),
        tool_context=SimpleNamespace(workspace_root=workspace),
    )


def _banner_lines(workspace: Path, size=(100, 40), color=False) -> list[str]:
    lines: list[str] = []
    with mock.patch.object(
        repl_surface.shutil,
        "get_terminal_size",
        lambda _fallback=None, s=size: os.terminal_size(s),
    ):
        print_banner(
            _loop(workspace),
            ["get_time", "run_command"],
            session_path="/tmp/demo-session.jsonl",
            write=lines.append,
            color=color,
        )
    return lines


def test_banner_does_not_repeat_status_line_facts(tmp_path: Path) -> None:
    """model 与 workspace 常驻状态行，横幅不再重复（省下的行留给回答）。"""
    text = "\n".join(_banner_lines(tmp_path))

    assert "provider" in text and "mock-model" in text
    assert "session" in text and "demo-session" in text
    assert "tools" in text and "2" in text
    assert "sandbox" in text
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
    from krelcode.ui import terminal_presenter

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
    from krelcode.ui import terminal_presenter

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
    presenter.tool_names = ["get_time"]
    presenter.session_path = "/tmp/demo-session.jsonl"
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
