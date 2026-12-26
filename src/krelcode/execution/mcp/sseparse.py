"""共享 SSE 行解析器（SSETransport 与 StreamableHTTPTransport 复用）。

按 SSE 规范：空行为事件边界；event:/data: 字段；':' 开头为注释；
data 多行以 \n 连接；无 event 字段时事件名默认 "message"。
同时解析 `id:`（last event ID，供断线重连 `Last-Event-ID` 恢复）与
`retry:`（服务器建议的重连毫秒数），旧调用方仍只消费 (event, data)。
"""

from __future__ import annotations

from typing import List, Optional, Tuple


class SSEParseLimitError(ValueError):
    """An SSE event exceeds a configured parser boundary."""


class SSEEventParser:
    def __init__(
        self,
        *,
        max_event_bytes: int = 4 * 1024 * 1024,
        max_buffer_bytes: int = 8 * 1024 * 1024,
        max_event_lines: int = 100_000,
    ) -> None:
        self.max_event_bytes = max(1, int(max_event_bytes))
        self.max_buffer_bytes = max(
            self.max_event_bytes, int(max_buffer_bytes))
        self.max_event_lines = max(1, int(max_event_lines))
        self._event = ""
        self._data: List[str] = []
        self._event_bytes = 0
        self._event_lines = 0
        # SSE 规范：id 字段出现即更新 last event ID（跨事件保留）
        self.last_event_id: Optional[str] = None
        # 服务器建议的重连间隔（毫秒）；None = 未下发
        self.retry_ms: Optional[int] = None

    def feed(self, line: str) -> Optional[Tuple[str, str]]:
        """喂一行（不含换行符）；到达事件边界时返回 (event_name, data)。"""
        if line == "":
            if not self._data:
                self._event = ""
                self._event_bytes = 0
                self._event_lines = 0
                return None
            data = "\n".join(self._data)
            event = self._event or "message"
            self._event = ""
            self._data = []
            self._event_bytes = 0
            self._event_lines = 0
            return event, data
        self._event_lines += 1
        self._event_bytes += len(line.encode("utf-8")) + 1
        if self._event_lines > self.max_event_lines:
            raise SSEParseLimitError(
                "SSE event 超过 max_sse_event_lines")
        if self._event_bytes > self.max_event_bytes:
            raise SSEParseLimitError(
                "SSE event 超过 max_sse_event_bytes")
        if self._event_bytes > self.max_buffer_bytes:
            raise SSEParseLimitError(
                "SSE parser buffer 超过 max_sse_buffer_bytes")
        if line.startswith(":"):
            return None  # 注释/心跳
        if line.startswith("event:"):
            self._event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            self._data.append(line[len("data:"):].lstrip())
        elif line.startswith("id:"):
            self.last_event_id = line[len("id:"):].lstrip()
        elif line.startswith("retry:"):
            raw = line[len("retry:"):].strip()
            try:
                self.retry_ms = max(0, int(raw))
            except ValueError:
                pass
        return None

    def flush(self) -> Optional[Tuple[str, str]]:
        """流结束时若有未派发事件则补发（无尾随空行的场景）。"""
        return self.feed("")
