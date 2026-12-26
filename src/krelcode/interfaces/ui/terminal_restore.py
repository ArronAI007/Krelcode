"""集中式终端恢复：任何退出路径都不能把终端留在 raw / alt-screen 里。

背景：行编辑器在**后台线程**里阻塞读 stdin。若进程在那一刻退出
（Ctrl+Z 挂起、SIGTERM、关闭窗口、或从别处触发退出），那个线程的
``finally`` 永远不会执行 —— 终端会被留在 raw 模式（不回显）或全屏页里，
用户回到 shell 后输入的字符看不见（"退出后终端不显示输入"就是这么来的）。

这里做三件事：
1. 首次进入 raw 模式前抓一份 termios 快照；
2. 提供幂等的 ``restore()``：还原 termios + 关鼠标/括号粘贴 + 显示光标 + 退出全屏；
3. 注册 atexit 与 SIGTERM/SIGHUP/SIGTSTP 钩子，保证异常退出也恢复。
"""

from __future__ import annotations

import atexit
import os
import signal
import sys
from typing import Any, Optional

from .tui.mouse import MOUSE_DISABLE

try:  # pragma: no cover - 非 POSIX 平台没有 termios
    import termios
except ImportError:  # pragma: no cover
    termios = None  # type: ignore[assignment]

BRACKETED_PASTE_OFF = "\x1b[?2004l"
SHOW_CURSOR = "\x1b[?25h"
LEAVE_ALT_SCREEN = "\x1b[?1049l"
EXIT_ALT_SCREEN = "\x1b[?1049h"

#: 终端操作可能抛的错误：termios.error 在部分版本里不是 OSError 子类
_TERMIOS_ERRORS: tuple[type[BaseException], ...] = (
    (OSError, ValueError, termios.error) if termios is not None
    else (OSError, ValueError)
)

__all__ = [
    "capture",
    "install_exit_hooks",
    "mark_alt_screen",
    "restore",
]

_state: dict[str, Any] = {
    "fd": None,
    "attrs": None,
    "alt_screen": False,
    "installed": False,
    "restoring": False,

}


def capture(fd: Optional[int] = None) -> None:
    """抓取进入 raw 模式前的 termios 快照（只抓一次）。"""
    if _state["attrs"] is not None or termios is None:
        return
    target = fd if fd is not None else _stdin_fd()
    if target is None:
        return
    try:
        _state["fd"] = target
        _state["attrs"] = termios.tcgetattr(target)
    except _TERMIOS_ERRORS:
        _state["fd"] = None


def mark_alt_screen(active: bool) -> None:
    _state["alt_screen"] = bool(active)


def _stdin_fd() -> Optional[int]:
    try:
        return sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return None


def _stdout_fd() -> Optional[int]:
    """真实终端 fd：全屏页会把 sys.stdout 换成 transcript 代理（无 fileno）。"""
    for stream in (sys.stdout, sys.__stdout__):
        if stream is None:
            continue
        try:
            return stream.fileno()
        except (AttributeError, OSError, ValueError):
            continue
    return None


def restore(*, leave_alt_screen: bool = True) -> None:
    """幂等恢复：termios + 鼠标 + 括号粘贴 + 光标（可选退出全屏页）。

    Ctrl+Z 挂起时不退出全屏页：``fg`` 回来后下一帧会重绘，保持视觉连续。
    """
    if _state["restoring"]:
        return
    if _state["attrs"] is None and _state["alt_screen"] is False:
        return  # 没进过 raw / 全屏页：什么都不用写
    _state["restoring"] = True
    try:
        fd = _state["fd"]
        attrs = _state["attrs"]
        if termios is not None and fd is not None and attrs is not None:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
            except _TERMIOS_ERRORS:
                pass
            _state["attrs"] = None
        out = _stdout_fd()
        if out is not None:
            sequence = MOUSE_DISABLE + BRACKETED_PASTE_OFF + SHOW_CURSOR
            if _state["alt_screen"] and leave_alt_screen:
                sequence += LEAVE_ALT_SCREEN
            try:
                os.write(out, sequence.encode("ascii"))
            except OSError:
                pass
            if leave_alt_screen:
                _state["alt_screen"] = False
    finally:
        _state["restoring"] = False


def _suspend(signum: int, _frame: object) -> None:
    """Ctrl+Z：先恢复终端再真正挂起，否则 shell 会拿到 raw 终端。"""
    restore(leave_alt_screen=False)
    signal.signal(signal.SIGTSTP, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTSTP)


def _terminate(signum: int, _frame: object) -> None:
    restore()
    try:
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    finally:
        os._exit(128 + int(signum))


def _restore_if_terminal() -> None:
    """atexit：只在真终端上写转义序列（管道/测试环境不写，避免噪声）。"""
    fd = _stdout_fd()
    if fd is None:
        return
    try:
        if not os.isatty(fd):
            return
    except OSError:
        return
    restore()


def install_exit_hooks() -> None:
    """注册 atexit 与信号钩子（幂等）。"""
    if _state["installed"]:
        return
    _state["installed"] = True
    atexit.register(_restore_if_terminal)
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _terminate)
        except _TERMIOS_ERRORS:
            pass
    tstp = getattr(signal, "SIGTSTP", None)
    if tstp is not None:
        try:
            signal.signal(tstp, _suspend)
        except _TERMIOS_ERRORS:
            pass
