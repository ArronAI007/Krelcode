"""Priority-aware trace retention with deterministic sampling and tail capture."""

from __future__ import annotations

import hashlib
import threading
from collections import deque
from dataclasses import dataclass
from typing import Mapping

from .models import EventEnvelope


@dataclass(frozen=True)
class RetentionResult:
    events: tuple[EventEnvelope, ...] = ()
    dropped: int = 0
    buffered: bool = False
    retained: bool = False


class TraceRetentionPolicy:
    """Keep critical/high-risk/long-tail traces and sample routine traffic."""

    _CRITICAL_NAMES = frozenset({
        "run_finished",
        "run_failed",
        "run_cancelled",
        "task_state_changed",
        "approval_requested",
        "approval_resolved",
        "permission_denied",
        "security_decision_recorded",
        "side_effect_confirmation_required",
        "artifact_lifecycle_changed",
        "error_classified",
        "error_occurred",
        "acceptance_evaluated",
        "interrupt_requested",
        "interrupt_acknowledged",
        "action_interrupted",
    })
    _ERROR_NAMES = frozenset({
        "run_failed",
        "error_classified",
        "error_occurred",
        "permission_denied",
        "action_interrupted",
    })
    _DEBUG_NAMES = frozenset({
        "llm_thinking_delta",
        "tool_output_delta",
        "context_assembled",
        "context_manifest_created",
        "context_dropped",
        "context_microcompacted",
        "context_compressed",
    })

    def __init__(
        self,
        *,
        sample_rate: float = 0.05,
        debug_sample_rate: float = 0.0,
        tail_buffer_events: int = 128,
        long_tail_sequence_threshold: int = 200,
        keep_high_risk: bool = True,
    ) -> None:
        self.sample_rate = min(1.0, max(0.0, float(sample_rate)))
        self.debug_sample_rate = min(
            1.0, max(0.0, float(debug_sample_rate)))
        self.tail_buffer_events = max(1, int(tail_buffer_events))
        self.long_tail_sequence_threshold = max(
            1, int(long_tail_sequence_threshold))
        self.keep_high_risk = bool(keep_high_risk)
        self._lock = threading.RLock()
        self._retained: set[str] = set()
        self._buffers: dict[str, deque[EventEnvelope]] = {}
        self._dropped: dict[str, int] = {}

    def process(self, envelope: EventEnvelope) -> RetentionResult:
        trace_id = envelope.trace_id or envelope.run_id
        with self._lock:
            if trace_id in self._retained:
                return RetentionResult(
                    (envelope,), retained=True)
            sampled = self._sampled(trace_id, self.sample_rate)
            if envelope.name in self._DEBUG_NAMES:
                if not self._sampled(trace_id, self.debug_sample_rate):
                    self._dropped[trace_id] = (
                        self._dropped.get(trace_id, 0) + 1)
                    return RetentionResult(dropped=1)
            if sampled:
                self._retained.add(trace_id)
                return RetentionResult(
                    self._flush(trace_id, envelope),
                    retained=True,
                )
            trigger = (
                envelope.name in self._ERROR_NAMES
                or (
                    self.keep_high_risk
                    and _has_high_risk(envelope.payload)
                )
                or (
                    envelope.name == "run_finished"
                    and envelope.sequence
                    >= self.long_tail_sequence_threshold
                )
            )
            if trigger:
                self._retained.add(trace_id)
                return RetentionResult(
                    self._flush(trace_id, envelope),
                    retained=True,
                )
            if envelope.name in {"run_finished", "run_cancelled"}:
                buffered = self._buffers.pop(trace_id, ())
                dropped = len(buffered)
                if dropped:
                    self._dropped[trace_id] = (
                        self._dropped.get(trace_id, 0) + dropped)
                return RetentionResult((envelope,), dropped=dropped)
            if envelope.name in self._CRITICAL_NAMES:
                return RetentionResult((envelope,))
            buffer = self._buffers.setdefault(
                trace_id, deque(maxlen=self.tail_buffer_events))
            if len(buffer) == buffer.maxlen:
                self._dropped[trace_id] = (
                    self._dropped.get(trace_id, 0) + 1)
            buffer.append(envelope)
            return RetentionResult(buffered=True)

    def dropped_for_trace(self, trace_id: str) -> int:
        with self._lock:
            return self._dropped.get(trace_id, 0)

    def retained(self, trace_id: str) -> bool:
        with self._lock:
            return trace_id in self._retained

    def _flush(
        self,
        trace_id: str,
        trigger: EventEnvelope,
    ) -> tuple[EventEnvelope, ...]:
        buffer = self._buffers.pop(trace_id, deque())
        return (*tuple(buffer), trigger)

    @staticmethod
    def _sampled(trace_id: str, rate: float) -> bool:
        if rate <= 0:
            return False
        if rate >= 1:
            return True
        value = int(hashlib.sha256(trace_id.encode("utf-8")).hexdigest()[:8], 16)
        return value / 0xFFFFFFFF < rate


def _has_high_risk(value: object) -> bool:
    if isinstance(value, Mapping):
        risk = value.get("risk")
        if isinstance(risk, str) and risk.lower() in {"high", "critical"}:
            return True
        if isinstance(risk, Mapping):
            level = str(risk.get("level") or "").lower()
            if level in {"high", "critical"} or bool(
                risk.get("requires_approval", False)
            ):
                return True
        if bool(value.get("high_risk", False)):
            return True
        return any(_has_high_risk(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_high_risk(item) for item in value)
    return False


__all__ = ["RetentionResult", "TraceRetentionPolicy"]
