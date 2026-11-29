"""Channel input validation and normalization into platform requests."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from typing import Mapping

from ..contracts.application import ApplicationRequestFactory
from ..contracts.channel import (
    ChannelBinding,
    ChannelInputEvent,
    ChannelInputKind,
    ChannelNormalizedInput,
    ChannelPolicy,
)


class ChannelInputRejected(ValueError):
    """The channel policy rejected one input event."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SlidingWindowRateLimiter:
    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = defaultdict(deque)

    def allow(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: float,
        now: float | None = None,
    ) -> bool:
        timestamp = time.monotonic() if now is None else float(now)
        floor = timestamp - max(0.1, float(window_seconds))
        events = self._events[key]
        while events and events[0] < floor:
            events.popleft()
        if len(events) >= max(1, int(limit)):
            return False
        events.append(timestamp)
        return True


class ChannelInputNormalizer:
    def __init__(
        self,
        policy: ChannelPolicy | None = None,
        *,
        rate_limiter: SlidingWindowRateLimiter | None = None,
    ) -> None:
        self.policy = policy or ChannelPolicy()
        self.rate_limiter = rate_limiter or SlidingWindowRateLimiter()

    def normalize(
        self,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> ChannelNormalizedInput:
        self._validate(binding, event)
        kind = ChannelInputKind(event.kind)
        text = event.text.strip()
        if kind is ChannelInputKind.COMMAND:
            text = " ".join(
                item for item in (event.command, event.arguments) if item)
        if not text and event.attachments:
            text = "[Channel attachment]"
        source = _application_source(event.thread.channel_id)
        application = ApplicationRequestFactory.from_input_source(
            source,
            goal=text or kind.value,
            metadata={
                "channel_id": event.thread.channel_id,
                "channel_thread_id": event.thread.thread_id,
                "external_user_id": event.sender.external_user_id,
                "input_kind": kind.value,
                "channel_event_id": event.event_id,
                **dict(event.metadata),
            },
        )
        return ChannelNormalizedInput(
            binding=binding,
            event=event,
            application=application,
            text=text,
            delivery=str(event.metadata.get("delivery") or "steer"),
            metadata={
                "attachment_count": len(event.attachments),
                "reply_to": event.reply_to,
            },
        )

    def _validate(
        self,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> None:
        kind = ChannelInputKind(event.kind)
        if kind not in self.policy.allowed_input_kinds:
            raise ChannelInputRejected(
                "input_kind_not_allowed",
                f"渠道不允许输入类型: {kind.value}",
            )
        size = max(
            len(event.text),
            len(event.command) + len(event.arguments),
        )
        if size > self.policy.max_input_chars:
            raise ChannelInputRejected(
                "input_too_large",
                f"输入长度 {size} 超过渠道上限 "
                f"{self.policy.max_input_chars}",
            )
        if len(event.attachments) > self.policy.max_attachments:
            raise ChannelInputRejected(
                "attachment_count",
                "附件数量超过渠道上限",
            )
        if any(
            item.size > binding.capabilities.max_attachment_bytes
            for item in event.attachments
        ):
            raise ChannelInputRejected(
                "attachment_too_large",
                "附件大小超过渠道上限",
            )
        key = (
            f"{event.thread.channel_id}:{event.sender.external_user_id}:"
            f"{event.thread.thread_id}"
        )
        if not self.rate_limiter.allow(
            key,
            limit=self.policy.rate_limit_events,
            window_seconds=self.policy.rate_limit_window_seconds,
        ):
            raise ChannelInputRejected(
                "rate_limited",
                "Channel 输入速率超过限制",
            )


def _application_source(channel_id: str) -> str:
    normalized = str(channel_id or "").strip().lower()
    if normalized in {"cli", "terminal", "repl"}:
        return "repl"
    if normalized in {"web", "webui"}:
        return "webui"
    if normalized in {"ide", "vscode", "jetbrains"}:
        return "ide"
    if normalized in {"sdk", "api"}:
        return "sdk"
    if normalized in {"cron", "schedule"}:
        return "schedule"
    return "event"


__all__ = [
    "ChannelInputNormalizer",
    "ChannelInputRejected",
    "SlidingWindowRateLimiter",
]
