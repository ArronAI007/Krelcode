"""Streaming timing, termination, SSE limits and retention contracts."""

from __future__ import annotations

import contextlib
import contextvars
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import AsyncIterator, Iterator, Mapping, TypeVar

from krelcode.core.errors import LLMError


class StreamTermination(str, Enum):
    COMPLETED = "completed"
    SSE_DONE = "sse_done"
    PROTOCOL_TERMINAL = "protocol_terminal"
    TRANSPORT_EOF_WITHOUT_TERMINAL = "transport_eof_without_terminal"
    CANCELLED = "cancelled"
    IDLE_TIMEOUT = "idle_timeout"
    DEADLINE_EXCEEDED = "deadline_exceeded"


class StreamTimingPhase(str, Enum):
    REQUEST_STARTED = "request_started"
    RESPONSE_HEADERS = "response_headers"
    FIRST_BYTE = "first_byte"
    FIRST_GENERATION = "first_generation"
    NORMAL_FINISHED = "normal_finished"


@dataclass(frozen=True)
class StreamTimingEvent:
    phase: StreamTimingPhase | str
    at: float
    provider_request_id: str = ""
    http_status: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "phase", StreamTimingPhase(self.phase))
        object.__setattr__(self, "at", max(0.0, float(self.at)))
        object.__setattr__(
            self, "provider_request_id",
            str(self.provider_request_id or "").strip())
        object.__setattr__(
            self, "http_status", max(0, int(self.http_status or 0)))


def response_request_id(headers: object) -> str:
    if isinstance(headers, Mapping):
        items = headers.items()
    else:
        raw_items = getattr(headers, "items", None)
        if not callable(raw_items):
            return ""
        items = raw_items()
    normalized = {
        str(key).lower(): str(value or "").strip()
        for key, value in items
    }
    for name in (
        "x-request-id",
        "request-id",
        "x-goog-request-id",
        "openai-request-id",
        "anthropic-request-id",
    ):
        if normalized.get(name):
            return normalized[name]
    return ""


@dataclass(frozen=True)
class SSEParseLimits:
    max_event_bytes: int = 1_048_576
    max_buffer_bytes: int = 2_097_152
    max_event_lines: int = 10_000
    max_parse_seconds: float = 5.0

    def __post_init__(self) -> None:
        for name in (
            "max_event_bytes",
            "max_buffer_bytes",
            "max_event_lines",
        ):
            object.__setattr__(
                self, name, max(1, int(getattr(self, name))))
        object.__setattr__(
            self, "max_parse_seconds",
            max(0.001, float(self.max_parse_seconds)),
        )


class ContentRetentionMode(str, Enum):
    METERING = "metering"
    FULL = "full"
    AUDIT = "audit"


@dataclass(frozen=True)
class ContentRetentionPolicy:
    mode: ContentRetentionMode | str = ContentRetentionMode.FULL
    max_content_bytes: int | None = None
    max_audit_bytes: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "mode", ContentRetentionMode(self.mode))
        if self.max_content_bytes is not None:
            object.__setattr__(
                self,
                "max_content_bytes",
                max(0, int(self.max_content_bytes)),
            )
        object.__setattr__(
            self, "max_audit_bytes",
            max(0, int(self.max_audit_bytes)),
        )


@dataclass(frozen=True)
class StreamRetentionStats:
    mode: str
    content_bytes_seen: int
    retained_content_bytes: int
    audit_bytes_seen: int
    retained_audit_bytes: int
    peak_buffer_bytes: int
    event_count: int
    content_truncated: bool = False
    audit_truncated: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", str(self.mode or ""))
        for name in (
            "content_bytes_seen",
            "retained_content_bytes",
            "audit_bytes_seen",
            "retained_audit_bytes",
            "peak_buffer_bytes",
            "event_count",
        ):
            object.__setattr__(
                self, name, max(0, int(getattr(self, name))))
        object.__setattr__(
            self, "content_truncated", bool(self.content_truncated))
        object.__setattr__(
            self, "audit_truncated", bool(self.audit_truncated))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "content_bytes_seen": self.content_bytes_seen,
            "retained_content_bytes": self.retained_content_bytes,
            "audit_bytes_seen": self.audit_bytes_seen,
            "retained_audit_bytes": self.retained_audit_bytes,
            "peak_buffer_bytes": self.peak_buffer_bytes,
            "event_count": self.event_count,
            "content_truncated": self.content_truncated,
            "audit_truncated": self.audit_truncated,
        }


class ContentAccumulator:
    """Retain generated text according to the selected streaming policy."""

    def __init__(self, policy: ContentRetentionPolicy) -> None:
        self.policy = policy
        self._content = bytearray()
        self._audit = bytearray()
        self.content_bytes_seen = 0
        self.audit_bytes_seen = 0
        self.event_count = 0
        self.peak_buffer_bytes = 0
        self.content_truncated = False
        self.audit_truncated = False

    def add_text(self, text: str) -> None:
        raw = text.encode("utf-8")
        self.content_bytes_seen += len(raw)
        self.event_count += 1
        if self.policy.mode is not ContentRetentionMode.METERING:
            self._append_limited(
                self._content,
                raw,
                self.policy.max_content_bytes,
                "content",
            )
        self._update_peak()

    def add_audit(self, data: str) -> None:
        raw = data.encode("utf-8")
        self.audit_bytes_seen += len(raw)
        if self.policy.mode is ContentRetentionMode.AUDIT:
            self._append_limited(
                self._audit,
                raw,
                self.policy.max_audit_bytes,
                "audit",
            )
        self._update_peak()

    def observe_parse_buffer(self, bytes_used: int) -> None:
        self.peak_buffer_bytes = max(
            self.peak_buffer_bytes, max(0, int(bytes_used)))

    def content(self) -> str | None:
        if self.policy.mode is ContentRetentionMode.METERING:
            return None
        return self._content.decode("utf-8", "replace")

    def audit_events(self) -> tuple[str, ...]:
        if not self._audit:
            return ()
        return tuple(
            self._audit.decode("utf-8", "replace").splitlines())

    def stats(self) -> StreamRetentionStats:
        return StreamRetentionStats(
            mode=str(getattr(
                self.policy.mode, "value", self.policy.mode)),
            content_bytes_seen=self.content_bytes_seen,
            retained_content_bytes=len(self._content),
            audit_bytes_seen=self.audit_bytes_seen,
            retained_audit_bytes=len(self._audit),
            peak_buffer_bytes=self.peak_buffer_bytes,
            event_count=self.event_count,
            content_truncated=self.content_truncated,
            audit_truncated=self.audit_truncated,
        )

    def _append_limited(
        self,
        target: bytearray,
        raw: bytes,
        limit: int | None,
        kind: str,
    ) -> None:
        remaining = len(raw)
        if limit is not None:
            remaining = max(0, min(remaining, limit - len(target)))
        if remaining < len(raw):
            if kind == "content":
                self.content_truncated = True
            else:
                self.audit_truncated = True
        if remaining:
            target.extend(raw[:remaining])

    def _update_peak(self) -> None:
        self.peak_buffer_bytes = max(
            self.peak_buffer_bytes,
            len(self._content) + len(self._audit),
        )


@dataclass(frozen=True)
class StreamControls:
    deadline_at: float | None = None
    sse_limits: SSEParseLimits = field(default_factory=SSEParseLimits)
    retention: ContentRetentionPolicy = field(
        default_factory=ContentRetentionPolicy)


_CURRENT_CONTROLS: contextvars.ContextVar[StreamControls] = (
    contextvars.ContextVar(
        "krelcode_stream_controls", default=StreamControls()))

_T = TypeVar("_T")


@contextlib.contextmanager
def use_stream_controls(
    *,
    deadline_at: float | None,
    sse_limits: SSEParseLimits,
    retention: ContentRetentionPolicy,
) -> Iterator[StreamControls]:
    controls = StreamControls(
        deadline_at=deadline_at,
        sse_limits=sse_limits,
        retention=retention,
    )
    token = _CURRENT_CONTROLS.set(controls)
    try:
        yield controls
    finally:
        _CURRENT_CONTROLS.reset(token)


def current_stream_controls() -> StreamControls:
    return _CURRENT_CONTROLS.get()


async def controlled_stream(
    events: AsyncIterator[_T],
    *,
    deadline_at: float | None,
    sse_limits: SSEParseLimits,
    retention: ContentRetentionPolicy,
) -> AsyncIterator[_T]:
    """Apply controls only while the provider advances, not while yielded."""
    iterator = events.__aiter__()
    try:
        while True:
            with use_stream_controls(
                deadline_at=deadline_at,
                sse_limits=sse_limits,
                retention=retention,
            ):
                try:
                    event = await iterator.__anext__()
                except StopAsyncIteration:
                    return
            yield event
    finally:
        close = getattr(iterator, "aclose", None)
        if callable(close):
            await close()


def check_stream_deadline(deadline_at: float | None) -> None:
    if deadline_at is not None and time.time() >= deadline_at:
        raise StreamDeadlineExceeded("LLM stream deadline exceeded")


class LLMStreamProtocolError(LLMError):
    """A protocol limit or malformed stream made completion unknowable."""


class LLMStreamTruncatedError(LLMError):
    """Transport ended without the provider's terminal event."""


class StreamIdleTimeout(TimeoutError):
    """No complete LLM event arrived within the idle interval."""


class StreamDeadlineExceeded(TimeoutError):
    """The logical call's absolute deadline expired."""


__all__ = [
    "ContentAccumulator",
    "ContentRetentionMode",
    "ContentRetentionPolicy",
    "LLMStreamProtocolError",
    "LLMStreamTruncatedError",
    "SSEParseLimits",
    "StreamControls",
    "StreamDeadlineExceeded",
    "StreamIdleTimeout",
    "StreamRetentionStats",
    "StreamTermination",
    "StreamTimingEvent",
    "StreamTimingPhase",
    "response_request_id",
    "check_stream_deadline",
    "controlled_stream",
    "current_stream_controls",
    "use_stream_controls",
]
