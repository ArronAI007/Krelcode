"""Per-subscriber event delivery classification, sampling and coalescing."""

from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from ..contracts.viewer import ViewerContext
from ..core.events import (
    ActionInterrupted,
    ApprovalRequested,
    ApprovalResolved,
    ArtifactLifecycleChanged,
    ErrorClassified,
    ErrorOccurred,
    InterruptAcknowledged,
    InterruptRequested,
    LLMStreamDelta,
    LLMThinkingDelta,
    PlanUpdated,
    ProgressUpdated,
    RunCancelled,
    RunFailed,
    RunFinished,
    RunStarted,
    SideEffectConfirmationRequired,
    TaskStateChanged,
    ToolCallCompleted,
    ToolCallStarted,
    ToolOutputDelta,
    ToolProgress,
    UsageUpdated,
    UserInputRequested,
    UserInputResolved,
)
from ..core.session_events import SessionEvent


class EventDeliveryClass(str, Enum):
    CRITICAL = "critical"
    COALESCED = "coalesced"
    DEBUG = "debug"


@dataclass(frozen=True)
class DeliveryDecision:
    deliver: bool
    event_class: EventDeliveryClass
    dropped_count: int = 0
    reason: str = ""


class EventDeliveryPolicy:
    """Critical events are never dropped; only lossy classes are sampled."""

    _CRITICAL = (
        RunStarted,
        RunFinished,
        RunFailed,
        RunCancelled,
        TaskStateChanged,
        PlanUpdated,
        ApprovalRequested,
        ApprovalResolved,
        UserInputRequested,
        UserInputResolved,
        ArtifactLifecycleChanged,
        ErrorClassified,
        ErrorOccurred,
        InterruptRequested,
        InterruptAcknowledged,
        ActionInterrupted,
        SideEffectConfirmationRequired,
        ToolCallStarted,
        ToolCallCompleted,
    )
    _COALESCED = (
        LLMStreamDelta,
        ProgressUpdated,
        ToolProgress,
        ToolOutputDelta,
        UsageUpdated,
    )
    _DEBUG = (LLMThinkingDelta,)

    def __init__(
        self,
        *,
        text_interval_seconds: float = 0.05,
        progress_interval_seconds: float = 0.5,
        tool_interval_seconds: float = 1.0,
        usage_interval_seconds: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.text_interval_seconds = max(0.0, float(text_interval_seconds))
        self.progress_interval_seconds = max(
            0.0, float(progress_interval_seconds))
        self.tool_interval_seconds = max(0.0, float(tool_interval_seconds))
        self.usage_interval_seconds = max(0.0, float(usage_interval_seconds))
        self.clock = clock
        self._last: dict[str, float] = {}
        self._dropped: dict[str, int] = {}

    def decide(
        self,
        event: SessionEvent,
        viewer: ViewerContext,
        *,
        subscriber_key: str,
    ) -> DeliveryDecision:
        item = event.event
        if isinstance(item, self._CRITICAL):
            dropped = self._take_dropped(subscriber_key, event.task_id)
            return DeliveryDecision(
                True, EventDeliveryClass.CRITICAL, dropped, "critical")
        if isinstance(item, self._DEBUG):
            if not viewer.can_debug:
                return DeliveryDecision(
                    False, EventDeliveryClass.DEBUG, 0, "debug_disabled")
            return self._windowed(
                subscriber_key,
                event.task_id,
                "debug",
                self.tool_interval_seconds,
                EventDeliveryClass.DEBUG,
            )
        if isinstance(item, self._COALESCED):
            interval = self._interval_for(item)
            return self._windowed(
                subscriber_key,
                event.task_id,
                f"coalesced:{type(item).__name__}",
                interval,
                EventDeliveryClass.COALESCED,
            )
        return DeliveryDecision(
            True, EventDeliveryClass.CRITICAL, 0, "default")

    def _windowed(
        self,
        subscriber_key: str,
        task_id: str,
        kind: str,
        interval: float,
        event_class: EventDeliveryClass,
    ) -> DeliveryDecision:
        key = f"{subscriber_key}\x1f{task_id}\x1f{kind}"
        now = self.clock()
        last = self._last.get(key)
        if interval > 0 and last is not None and now - last < interval:
            self._dropped[key] = self._dropped.get(key, 0) + 1
            return DeliveryDecision(
                False, event_class, 0, "coalesced")
        self._last[key] = now
        return DeliveryDecision(
            True,
            event_class,
            self._dropped.pop(key, 0),
            "window_elapsed",
        )

    def _interval_for(self, item: object) -> float:
        if isinstance(item, LLMStreamDelta):
            return self.text_interval_seconds
        if isinstance(item, (ToolProgress, ToolOutputDelta)):
            return self.tool_interval_seconds
        if isinstance(item, UsageUpdated):
            return self.usage_interval_seconds
        return self.progress_interval_seconds

    def _take_dropped(self, subscriber_key: str, task_id: str) -> int:
        prefix = f"{subscriber_key}\x1f{task_id}\x1f"
        total = 0
        for key in tuple(self._dropped):
            if key.startswith(prefix):
                total += self._dropped.pop(key, 0)
        return total


__all__ = [
    "DeliveryDecision",
    "EventDeliveryClass",
    "EventDeliveryPolicy",
]
