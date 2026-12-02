"""Coarse durable model-attempt phases without token-level persistence."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional
from uuid import uuid4

from .tool_invocation import (
    ToolInvocationRecord,
    tool_invocations_from_raw,
)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


class ModelPhaseStatus(str, Enum):
    REQUEST_PREPARED = "request_prepared"
    RESPONSE_COMMITTED = "response_committed"
    FAILED = "failed"


class ModelAttemptLimitExceeded(RuntimeError):
    def __init__(
        self,
        task_id: str,
        request_id: str,
        attempts: int,
    ) -> None:
        self.task_id = task_id
        self.request_id = request_id
        self.attempts = attempts
        super().__init__(
            "模型请求阶段达到重启上限: "
            f"{request_id} attempts={attempts}")


@dataclass(frozen=True)
class ModelPhaseRecord:
    task_id: str
    turn_id: str
    phase: ModelPhaseStatus | str
    step: int = 0
    request_id: str = ""
    provider: str = ""
    model: str = ""
    request_digest: str = ""
    response_digest: str = ""
    response: Mapping[str, object] = field(default_factory=dict)
    usage: Mapping[str, object] = field(default_factory=dict)
    tool_invocations: tuple[ToolInvocationRecord, ...] = ()
    finish_reason: str = ""
    attempt: int = 1
    error: str = ""
    recovery_action: str = ""
    created_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)
    record_id: str = field(default_factory=lambda: (
        f"model-phase-{uuid4().hex[:16]}"))

    def __post_init__(self) -> None:
        for name in (
            "task_id", "turn_id", "request_id", "provider", "model",
            "request_digest", "response_digest", "error",
            "recovery_action", "record_id", "finish_reason",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "phase", ModelPhaseStatus(self.phase))
        object.__setattr__(self, "step", max(0, int(self.step)))
        object.__setattr__(self, "attempt", max(1, int(self.attempt)))
        object.__setattr__(
            self, "response", MappingProxyType(dict(self.response)))
        object.__setattr__(
            self, "usage", MappingProxyType(dict(self.usage)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(
            self,
            "tool_invocations",
            tuple(self.tool_invocations),
        )
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "record_id": self.record_id,
            "task_id": self.task_id,
            "turn_id": self.turn_id,
            "phase": ModelPhaseStatus(self.phase).value,
            "step": self.step,
            "request_id": self.request_id,
            "provider": self.provider,
            "model": self.model,
            "request_digest": self.request_digest,
            "response_digest": self.response_digest,
            "response": dict(self.response),
            "usage": dict(self.usage),
            "tool_invocations": [
                item.to_dict() for item in self.tool_invocations
            ],
            "finish_reason": self.finish_reason,
            "attempt": self.attempt,
            "error": self.error,
            "recovery_action": self.recovery_action,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }
        payload["digest"] = _digest(payload)
        return payload

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ModelPhaseRecord":
        response = raw.get("response")
        usage = raw.get("usage")
        metadata = raw.get("metadata")
        return cls(
            task_id=str(raw.get("task_id") or ""),
            turn_id=str(raw.get("turn_id") or ""),
            phase=str(raw.get("phase") or "failed"),
            step=int(str(raw.get("step") or 0)),
            request_id=str(raw.get("request_id") or ""),
            provider=str(raw.get("provider") or ""),
            model=str(raw.get("model") or ""),
            request_digest=str(raw.get("request_digest") or ""),
            response_digest=str(raw.get("response_digest") or ""),
            response=(
                dict(response) if isinstance(response, Mapping) else {}),
            usage=dict(usage) if isinstance(usage, Mapping) else {},
            tool_invocations=tool_invocations_from_raw(
                raw.get("tool_invocations")),
            finish_reason=str(raw.get("finish_reason") or ""),
            attempt=int(str(raw.get("attempt") or 1)),
            error=str(raw.get("error") or ""),
            recovery_action=str(raw.get("recovery_action") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
            record_id=str(raw.get("record_id") or ""),
        )


def model_message_payload(message: object) -> Mapping[str, object]:
    calls = getattr(message, "tool_calls", None)
    return {
        "role": str(getattr(message, "role", "") or ""),
        "content": getattr(message, "content", None),
        "tool_calls": [
            {
                "id": str(getattr(call, "id", "") or ""),
                "name": str(getattr(call, "name", "") or ""),
                "arguments": dict(getattr(call, "arguments", {}) or {}),
            }
            for call in (calls or ())
        ],
        "provider_meta": (
            dict(getattr(message, "provider_meta", {}) or {})
            if getattr(message, "provider_meta", None) is not None else {}
        ),
    }


def model_request_digest(
    messages: object,
    tools: object,
    *,
    provider: str = "",
    model: str = "",
) -> str:
    return _digest({
        "provider": provider,
        "model": model,
        "messages": [
            model_message_payload(message)
            for message in messages
        ] if isinstance(messages, (list, tuple)) else [],
        "tools": tools,
    })


__all__ = [
    "ModelAttemptLimitExceeded",
    "ModelPhaseRecord",
    "ModelPhaseStatus",
    "model_message_payload",
    "model_request_digest",
]
