"""全屏转写区按键路由（编辑器与 alt_screen 之间的窄接口）。

编辑器只负责"这个按键是不是转写区的"，具体行为在 surface 上实现。
拆成 mixin 是因为编辑器主体已接近单文件体积上限。
"""

from __future__ import annotations

from typing import Callable, Optional

#: 转写区专用按键（pi 的 tui.altScreen.*）：先于编辑器动作处理。
VIEWPORT_KEYS: dict[bytes, str] = {
    b"[5~": "pageup", b"[6~": "pagedown",
    b"[5;2~": "pageup", b"[6;2~": "pagedown",
    b"[H": "home", b"[1~": "home", b"OH": "home",
    b"[F": "end", b"[4~": "end", b"OF": "end",
    b"[1;6A": "prompt-prev", b"[1;5A": "prompt-prev",
    b"[1;6B": "prompt-next", b"[1;5B": "prompt-next",
    b"[70;6u": "search", b"[70;5u": "search",
    b"\x14": "toggle-thinking",   # Ctrl+T：折叠/展开推理块（pi app.thinking.toggle）
}

__all__ = ["VIEWPORT_KEYS", "ViewportKeyRouting"]


class ViewportKeyRouting:
    """宿主需提供 ``_on_viewport_key`` 与 ``_viewport_search_active``。"""

    _on_viewport_key: Optional[Callable[[str], bool]]
    _viewport_search_active: Optional[Callable[[], bool]]

    def viewport_key_for(self, sequence: bytes) -> str:
        return VIEWPORT_KEYS.get(sequence, "")

    def route_viewport(self, key: str) -> bool:
        handler = self._on_viewport_key
        return bool(handler(key)) if handler is not None else False

    def search_active(self) -> bool:
        probe = self._viewport_search_active
        return bool(probe()) if probe is not None else False
