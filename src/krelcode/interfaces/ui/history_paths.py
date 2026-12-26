"""输入历史（↑/↓ 翻阅）的落盘位置：**按会话隔离**。

旧行为：所有会话共用一个 `~/.krelcode/history.jsonl`，于是把新对话的输入框
按 ↑ 会翻出别的会话（甚至别的项目）的提示词 —— 用户看到"历史聊天记录串台"。

现在：每个会话一份 `<state>/history/<session>.jsonl`；显式
`KRELCODE_HISTORY_FILE` 仍然覆盖（那是用户主动指定的共享历史）。
"""

from __future__ import annotations

import os
import pathlib
from typing import Optional

from krelcode.core.layout import UserLayout

__all__ = ["prompt_history_path"]

CONSOLE_HISTORY_KEY = "console"


def prompt_history_path(
    session_path: Optional[str],
    *,
    layout: Optional[UserLayout] = None,
) -> pathlib.Path:
    """当前会话的输入历史文件路径。"""
    override = os.environ.get("KRELCODE_HISTORY_FILE")
    if override:
        return pathlib.Path(override).expanduser()
    base = layout if layout is not None else UserLayout.default()
    key = (
        pathlib.Path(session_path).stem
        if session_path else CONSOLE_HISTORY_KEY)
    return base.session_history(key)
