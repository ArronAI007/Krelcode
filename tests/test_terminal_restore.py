"""退出时的终端恢复：任何路径都不能把终端留在 raw / alt-screen 里。

回归背景：行编辑器在后台线程阻塞读 stdin；进程在那一刻退出（Ctrl+Z、
SIGTERM、挂断）时那个线程的 finally 不会跑，终端留在 raw 模式 ——
用户回到 shell 后输入的字符看不见（"退出后不显示输入"）。
"""

from __future__ import annotations

import os

import pytest

from krelcode.interfaces.ui import terminal_restore


class _FakeTermios:
    TCSADRAIN = 1

    def __init__(self) -> None:
        self.saved = None
        self.applied = None

    def tcgetattr(self, fd):  # noqa: ANN001 - 测试替身
        del fd
        self.saved = ["attrs"]
        return ["attrs"]

    def tcsetattr(self, fd, when, attrs):  # noqa: ANN001 - 测试替身
        del fd, when
        self.applied = attrs


@pytest.fixture
def restore_env(monkeypatch):
    fake = _FakeTermios()
    monkeypatch.setattr(terminal_restore, "termios", fake)
    written = bytearray()
    r, w = os.pipe()
    monkeypatch.setattr(terminal_restore, "_stdout_fd", lambda: w)
    monkeypatch.setattr(terminal_restore, "_stdin_fd", lambda: 0)
    monkeypatch.setattr(
        terminal_restore.os, "write",
        lambda fd, data: (written.extend(data), len(data))[1])
    state = terminal_restore._state
    state.update({"fd": None, "attrs": None, "alt_screen": False,
                  "installed": False, "restoring": False, "dirty": False})
    try:
        yield fake, written
    finally:
        os.close(r)
        os.close(w)
        state.update({"fd": None, "attrs": None, "alt_screen": False,
                      "installed": False, "restoring": False})


def test_capture_is_idempotent(restore_env) -> None:
    fake, _written = restore_env
    terminal_restore.capture(0)
    terminal_restore.capture(0)
    assert terminal_restore._state["attrs"] == ["attrs"]
    assert fake.saved == ["attrs"]


def test_restore_puts_termios_back_and_closes_fullscreen(restore_env) -> None:
    fake, written = restore_env
    terminal_restore.capture(0)
    terminal_restore.mark_alt_screen(True)
    terminal_restore.restore()
    assert fake.applied == ["attrs"], "termios 必须被还原"
    frame = bytes(written)
    assert b"\x1b[?1002l" in frame, "鼠标拖动上报必须关闭"
    assert b"\x1b[?2004l" in frame, "括号粘贴必须关闭"
    assert b"\x1b[?25h" in frame, "光标必须显示"
    assert b"\x1b[?1049l" in frame, "必须退出全屏页"


def test_restore_is_idempotent(restore_env) -> None:
    fake, written = restore_env
    terminal_restore.capture(0)
    terminal_restore.restore()
    first = len(written)
    terminal_restore.restore()
    assert fake.applied == ["attrs"]


def test_suspend_keeps_fullscreen_but_restores_termios(restore_env) -> None:
    """Ctrl+Z 挂起时不退出全屏页（fg 后下一帧重绘），但要还原 termios。"""
    fake, written = restore_env
    terminal_restore.capture(0)
    terminal_restore.mark_alt_screen(True)
    terminal_restore.restore(leave_alt_screen=False)
    assert fake.applied == ["attrs"]
    assert b"\x1b[?1049l" not in bytes(written)
    assert terminal_restore._state["alt_screen"] is True


def test_restore_without_capture_is_noop(restore_env) -> None:
    """没进过 raw / 全屏页时不得往终端写任何转义序列（避免测试/子进程噪声）。"""
    fake, written = restore_env
    terminal_restore.restore()
    assert fake.applied is None
    assert bytes(written) == b""


def test_install_exit_hooks_is_idempotent(restore_env) -> None:
    terminal_restore.install_exit_hooks()
    assert terminal_restore._state["installed"] is True
    terminal_restore.install_exit_hooks()  # 不重复注册、不抛错
    assert terminal_restore._state["installed"] is True
