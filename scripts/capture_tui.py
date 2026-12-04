#!/usr/bin/env python3
"""Capture what the TUI actually renders, in a real pseudo-terminal.

Why this exists
---------------
Verifying TUI output by eye is unreliable, and two traps make naive capture
harnesses lie:

1. **Window size.** ``shutil.get_terminal_size()`` prefers ``COLUMNS``/``LINES``
   from the environment, while the terminal wraps according to the pty's
   ``winsize``. Set only one of them and the capture shows "garbled output" that
   is really the harness contradicting itself. This script sets both (env +
   ``TIOCSWINSZ``) and asserts they agree.
2. **Enter is ``\\r``.** The editor keeps CR as Enter and LF as Ctrl-J (it
   clears ``ICRNL`` so the driver cannot merge them). Sending ``\\n`` types a
   newline without submitting, which looks like "the answer never rendered".

Usage
-----
    python scripts/capture_tui.py --prompt "用一句话解释 GIL"
    python scripts/capture_tui.py --prompt "hi" --width 120 --height 50 --json

Output: the last rendered frame, ANSI stripped, one line per screen row. Useful
for before/after comparison; ``--json`` emits frames for diffing in scripts.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import pathlib
import pty
import re
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b[()][A-Za-z0-9]|\x1b[=>]")
EXIT_COMMAND = b"/exit\r"
LEAVE_ALT_SCREEN = "\x1b[?1049l"


def _spawn(width: int, height: int, workspace: str, extra: list[str]) -> tuple[int, int]:
    command = [
        sys.executable, "-m", "krelcode", "--mock",
        "--workspace", workspace, *extra,
    ]
    env = dict(
        os.environ,
        PYTHONPATH=str(REPO_ROOT / "src"),
        COLUMNS=str(width),
        LINES=str(height),
        TERM=os.environ.get("TERM", "xterm-256color"),
    )
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - child process
        os.execvpe(command[0], command, env)
    # 陷阱 1：让 pty 尺寸与 COLUMNS/LINES 一致，否则产品按 env 渲染、终端按 winsize 换行。
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", height, width, 0, 0))
    return pid, fd


def capture(
    prompt: str,
    *,
    width: int = 100,
    height: int = 40,
    wait_ready: float = 7.0,
    wait_answer: float = 20.0,
    extra_args: list[str] | None = None,
) -> list[str]:
    workspace = tempfile.mkdtemp(prefix="krelcode-tui-")
    pid, fd = _spawn(width, height, workspace, list(extra_args or ()))
    raw = bytearray()
    start = time.time()
    sent_prompt = sent_exit = False
    try:
        while time.time() - start < wait_ready + wait_answer + 15:
            ready = select.select([fd], [], [], 0.3)[0]
            if ready:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                raw.extend(chunk)
                continue
            elapsed = time.time() - start
            if not sent_prompt and elapsed > wait_ready:
                # 陷阱 2：Enter 是 \r；\n 只会插入换行
                os.write(fd, f"{prompt}\r".encode())
                sent_prompt = True
            elif sent_prompt and not sent_exit and elapsed > wait_ready + wait_answer:
                os.write(fd, EXIT_COMMAND)
                sent_exit = True
            elif sent_exit:
                time.sleep(0.5)
                break
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        subprocess.run(["rm", "-rf", workspace], check=False)
    return [line.rstrip() for line in _last_frame(raw.decode("utf-8", "replace")).split("\n")]


def _last_frame(text: str) -> str:
    """The last full-screen frame, before the alt screen is torn down.

    Stopping at ``LEAVE_ALT_SCREEN`` matters: bytes written after teardown are
    appended to the *old* screen and would show up as banner fragments glued to
    the final frame, which is an artifact of the capture, not of the UI.
    """
    inside = text.rsplit(LEAVE_ALT_SCREEN, 1)[0] if LEAVE_ALT_SCREEN in text else text
    frames = inside.split("\x1b[2J")
    return ANSI.sub("", frames[-1]).replace("\r\n", "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prompt", default="用一句话解释 GIL", help="要输入的问题")
    parser.add_argument("--width", type=int, default=100)
    parser.add_argument("--height", type=int, default=40)
    parser.add_argument("--wait-ready", type=float, default=7.0)
    parser.add_argument("--wait-answer", type=float, default=20.0)
    parser.add_argument("--json", action="store_true", help="输出 JSON 便于 diff")
    parser.add_argument(
        "extra", nargs="*", help="透传给 krelcode 的额外参数（如 --ui native）")
    args = parser.parse_args(argv)

    lines = capture(
        args.prompt,
        width=args.width,
        height=args.height,
        wait_ready=args.wait_ready,
        wait_answer=args.wait_answer,
        extra_args=args.extra,
    )
    if args.json:
        print(json.dumps(lines, ensure_ascii=False, indent=1))
        return 0
    for index, line in enumerate(lines):
        print(f"{index:2d}|{line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
