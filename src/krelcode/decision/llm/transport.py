"""HTTP 传输抽象：同步实现（urllib）+ asyncio 桥 + SSE 解析。

传输层被锁在 llm 包内部；adapter 只面对 TransportResponse / aiter_lines /
sse_data_events 三个统一入口。测试注入 FakeTransport 即可完全离线。
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, Iterator, Optional, Protocol, cast

from krelcode.core.errors import LLMError
from .streaming import (
    LLMStreamProtocolError,
    check_stream_deadline,
    current_stream_controls,
)

_SENTINEL = object()


# ---------------------------------------------------------------------------
# 传输抽象
# ---------------------------------------------------------------------------

class TransportResponse(Protocol):
    status: int
    headers: Dict[str, str]

    def read(self) -> bytes: ...
    def iter_lines(self) -> Iterator[bytes]: ...
    def close(self) -> None: ...


class Transport(Protocol):
    def send(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> TransportResponse: ...


@dataclass
class UrllibResponse:
    status: int
    headers: Dict[str, str]
    _resp: Any = field(repr=False)

    def read(self) -> bytes:
        try:
            data = self._resp.read()
            if not isinstance(data, bytes):
                raise TypeError("transport read() 必须返回 bytes")
            return data
        finally:
            self.close()

    def iter_lines(self) -> Iterator[bytes]:
        try:
            for line in self._resp:
                yield line
        finally:
            self.close()

    def close(self) -> None:
        try:
            self._resp.close()
        except Exception:
            pass


class UrllibTransport:
    """默认传输：标准库 urllib。HTTP 错误(4xx/5xx)也作为响应返回，
    由 adapter 决定如何抛错（能读到错误响应体，便于诊断）。"""

    def send(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[bytes],
        timeout: float,
    ) -> TransportResponse:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
            return UrllibResponse(resp.status, _lower(resp.headers), resp)
        except urllib.error.HTTPError as e:
            raw_body = b""
            try:
                raw_body = e.read()
            except Exception:
                pass
            return _BytesResponse(e.code, _lower(getattr(e, "headers", None)), raw_body)
        except urllib.error.URLError as e:
            raise LLMError(f"LLM 网络错误: {e.reason}") from e
        except TimeoutError as e:
            raise LLMError("LLM 请求超时") from e


@dataclass
class _BytesResponse:
    """内存响应（HTTP 错误体 / 测试 FakeTransport 复用）。"""

    status: int
    headers: Dict[str, str]
    body: bytes

    def read(self) -> bytes:
        return self.body

    def iter_lines(self) -> Iterator[bytes]:
        return iter(self.body.splitlines(keepends=True))

    def close(self) -> None:
        pass


def _lower(headers: Any) -> Dict[str, str]:
    if not headers:
        return {}
    return {k.lower(): v for k, v in headers.items()}


# ---------------------------------------------------------------------------
# asyncio 桥：同步阻塞 IO → 协程
# ---------------------------------------------------------------------------

async def asend(
    transport: Transport,
    method: str,
    url: str,
    headers: Dict[str, str],
    body: Optional[bytes],
    timeout: float,
) -> TransportResponse:
    return await asyncio.to_thread(transport.send, method, url, headers, body, timeout)


async def aread(resp: TransportResponse) -> bytes:
    return await asyncio.to_thread(resp.read)


async def aiter_lines(resp: TransportResponse) -> AsyncIterator[bytes]:
    it = resp.iter_lines()
    while True:
        line = await asyncio.to_thread(next, it, _SENTINEL)
        if line is _SENTINEL:
            return
        if not isinstance(line, bytes):
            raise TypeError("transport iter_lines() 必须产出 bytes")
        yield line


# ---------------------------------------------------------------------------
# SSE 解析（OpenAI 与 Anthropic 的流式都是 SSE，帧结构一致，data 语义不同）
# ---------------------------------------------------------------------------

class SSEDone(Exception):
    """收到 data: [DONE]（OpenAI 风格终止标记）。"""


@dataclass(frozen=True)
class SSEData:
    data: str
    first_byte_at: float
    received_at: float
    event_bytes: int
    event_lines: int
    buffered_bytes: int
    done: bool = False
    first_byte_only: bool = False


async def sse_data_events_measured(
    resp: TransportResponse,
) -> AsyncIterator[SSEData]:
    """解析 SSE 流，逐事件 yield data 字段内容（多行 data 用 \\n 连接）。

    - 空行 = 事件边界
    - 忽略 event: / id: / retry: 行（adapter 用 data 内的 type 字段分发）
    - data: [DONE] → 结束
    - 非法 JSON 在这里统一抛 LLMError
    """
    data_lines: list[str] = []
    controls = current_stream_controls()
    limits = controls.sse_limits
    stream_first_byte_at = 0.0
    event_started_at = 0.0
    event_lines = 0
    event_bytes = 0
    async for raw in aiter_lines(resp):
        check_stream_deadline(controls.deadline_at)
        received_at = time.time()
        if not stream_first_byte_at:
            stream_first_byte_at = received_at
            yield SSEData(
                data="",
                first_byte_at=stream_first_byte_at,
                received_at=received_at,
                event_bytes=0,
                event_lines=0,
                buffered_bytes=0,
                first_byte_only=True,
            )
        if not event_started_at:
            event_started_at = received_at
        event_lines += 1
        if event_lines > limits.max_event_lines:
            raise LLMStreamProtocolError(
                "SSE event line limit exceeded")
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line == "":
            if data_lines:
                data = "\n".join(data_lines)
                done = data.strip() == "[DONE]"
                yield SSEData(
                    data=data,
                    first_byte_at=stream_first_byte_at,
                    received_at=received_at,
                    event_bytes=event_bytes,
                    event_lines=event_lines,
                    buffered_bytes=event_bytes,
                    done=done,
                )
                data_lines = []
                if done:
                    return
            event_started_at = 0.0
            event_lines = 0
            event_bytes = 0
            continue
        if line.startswith(":"):  # SSE 注释/心跳
            continue
        if line.startswith("data:"):
            payload = line[len("data:"):].lstrip()
            payload_bytes = len(payload.encode("utf-8"))
            event_bytes += payload_bytes
            if event_bytes > limits.max_event_bytes:
                raise LLMStreamProtocolError(
                    "SSE single event byte limit exceeded")
            if event_bytes > limits.max_buffer_bytes:
                raise LLMStreamProtocolError(
                    "SSE buffered event byte limit exceeded")
            if (
                event_started_at
                and received_at - event_started_at
                > limits.max_parse_seconds
            ):
                raise LLMStreamProtocolError(
                    "SSE event parse deadline exceeded")
            data_lines.append(payload)
        # 其他字段行（event:/id:/retry:）忽略
    if data_lines:
        check_stream_deadline(controls.deadline_at)
        yield SSEData(
            data="\n".join(data_lines),
            first_byte_at=stream_first_byte_at or time.time(),
            received_at=time.time(),
            event_bytes=event_bytes,
            event_lines=event_lines,
            buffered_bytes=event_bytes,
        )


async def sse_data_events(resp: TransportResponse) -> AsyncIterator[str]:
    """Compatibility view that preserves the original data-only API."""
    async for event in sse_data_events_measured(resp):
        if event.first_byte_only:
            continue
        if event.done:
            return
        yield event.data


async def parse_json_event(data: str, provider: str) -> Dict[str, Any]:
    controls = current_stream_controls()
    check_stream_deadline(controls.deadline_at)
    started = time.time()
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError as e:
        raise LLMError(f"[{provider}] SSE data 非法 JSON: {data[:200]!r} ({e})") from e
    if not isinstance(parsed, dict):
        raise LLMError(f"[{provider}] SSE data 必须是 JSON object")
    if (
        time.time() - started
        > controls.sse_limits.max_parse_seconds
    ):
        raise LLMStreamProtocolError(
            f"[{provider}] SSE JSON parse deadline exceeded")
    check_stream_deadline(controls.deadline_at)
    return cast(Dict[str, Any], parsed)
