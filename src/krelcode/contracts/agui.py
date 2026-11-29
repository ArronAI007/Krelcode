"""AG-UI wire contracts for run input and streaming output events."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional

AGUI_PROTOCOL_NAME = "AG-UI"
AGUI_PROTOCOL_VERSION = "0.1"

AGUI_RUN_STARTED = "RUN_STARTED"
AGUI_RUN_FINISHED = "RUN_FINISHED"
AGUI_RUN_ERROR = "RUN_ERROR"
AGUI_STEP_STARTED = "STEP_STARTED"
AGUI_STEP_FINISHED = "STEP_FINISHED"
AGUI_TEXT_MESSAGE_START = "TEXT_MESSAGE_START"
AGUI_TEXT_MESSAGE_CONTENT = "TEXT_MESSAGE_CONTENT"
AGUI_TEXT_MESSAGE_END = "TEXT_MESSAGE_END"
AGUI_TOOL_CALL_START = "TOOL_CALL_START"
AGUI_TOOL_CALL_ARGS = "TOOL_CALL_ARGS"
AGUI_TOOL_CALL_END = "TOOL_CALL_END"
AGUI_STATE_SNAPSHOT = "STATE_SNAPSHOT"
AGUI_STATE_DELTA = "STATE_DELTA"
AGUI_MESSAGES_SNAPSHOT = "MESSAGES_SNAPSHOT"
AGUI_RAW = "RAW"
AGUI_CUSTOM = "CUSTOM"


@dataclass(frozen=True)
class AGUIEvent:
    type: str
    payload: Mapping[str, object] = field(default_factory=dict)
    event_id: str = ""
    cursor: str = ""
    timestamp: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "type", str(self.type or "").strip())
        if not self.type:
            raise ValueError("AGUIEvent.type 不能为空")
        object.__setattr__(
            self, "payload", MappingProxyType(dict(self.payload)))
        object.__setattr__(self, "event_id", str(self.event_id or ""))
        object.__setattr__(self, "cursor", str(self.cursor or ""))
        object.__setattr__(
            self, "timestamp", max(0.0, float(self.timestamp)))

    def to_dict(self) -> dict[str, object]:
        return {
            "type": self.type,
            **dict(self.payload),
            **({"eventId": self.event_id} if self.event_id else {}),
            **({"cursor": self.cursor} if self.cursor else {}),
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True)
class AGUIMessage:
    id: str
    role: str
    content: str = ""
    name: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("id", "role", "content", "name"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.role:
            raise ValueError("AGUIMessage.role 不能为空")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": self.id,
            "role": self.role,
            "content": self.content,
        }
        if self.name:
            payload["name"] = self.name
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload


@dataclass(frozen=True)
class AGUIRunInput:
    thread_id: str
    run_id: str
    messages: tuple[AGUIMessage, ...]
    state: Mapping[str, object] = field(default_factory=dict)
    tools: tuple[Mapping[str, object], ...] = ()
    context: tuple[Mapping[str, object], ...] = ()
    forwarded_props: Mapping[str, object] = field(default_factory=dict)
    after_sequence: int = 0
    resume_task_id: str = ""
    viewer_roles: tuple[str, ...] = ("owner",)
    detail_level: str = "business"
    recovery_mode: str = "auto"

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "thread_id", str(self.thread_id or "").strip())
        object.__setattr__(self, "run_id", str(self.run_id or "").strip())
        if not self.thread_id:
            raise ValueError("AG-UI RunAgentInput 缺少 threadId")
        if not self.run_id:
            object.__setattr__(self, "run_id", f"run-{uuid.uuid4().hex}")
        object.__setattr__(self, "messages", tuple(self.messages))
        object.__setattr__(self, "state", MappingProxyType(dict(self.state)))
        object.__setattr__(self, "tools", tuple(
            MappingProxyType(dict(item)) for item in self.tools))
        object.__setattr__(self, "context", tuple(
            MappingProxyType(dict(item)) for item in self.context))
        object.__setattr__(
            self, "forwarded_props",
            MappingProxyType(dict(self.forwarded_props)))
        object.__setattr__(
            self, "after_sequence", max(0, int(self.after_sequence)))
        object.__setattr__(
            self, "resume_task_id", str(self.resume_task_id or "").strip())
        object.__setattr__(
            self, "viewer_roles",
            tuple(str(item) for item in self.viewer_roles if str(item)),
        )
        object.__setattr__(
            self, "detail_level", str(self.detail_level or "business"))
        recovery_mode = str(self.recovery_mode or "auto").strip().lower()
        if recovery_mode not in {"auto", "events", "snapshot"}:
            recovery_mode = "auto"
        object.__setattr__(self, "recovery_mode", recovery_mode)

    @property
    def latest_user_text(self) -> str:
        for message in reversed(self.messages):
            if message.role == "user" and message.content:
                return message.content
        return ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "AGUIRunInput":
        messages_raw = raw.get("messages")
        messages = tuple(
            _message(value)
            for value in messages_raw
            if isinstance(value, Mapping)
        ) if isinstance(messages_raw, (list, tuple)) else ()
        forwarded_raw = raw.get("forwardedProps")
        forwarded = (
            dict(forwarded_raw)
            if isinstance(forwarded_raw, Mapping) else {}
        )
        state_raw = raw.get("state")
        state = dict(state_raw) if isinstance(state_raw, Mapping) else {}
        after = (
            forwarded.get("afterSequence")
            or state.get("afterSequence")
            or state.get("cursor")
            or 0
        )
        return cls(
            thread_id=str(raw.get("threadId") or ""),
            run_id=str(raw.get("runId") or ""),
            messages=messages,
            state=state,
            tools=_mapping_tuple(raw.get("tools")),
            context=_mapping_tuple(raw.get("context")),
            forwarded_props=forwarded,
            after_sequence=_int(after),
            resume_task_id=str(
                forwarded.get("taskId")
                or state.get("taskId")
                or ""),
            viewer_roles=_strings(
                forwarded.get("roles")
                or forwarded.get("viewerRoles")
                or state.get("roles")
                or ("owner",)),
            detail_level=str(
                forwarded.get("detailLevel")
                or state.get("detailLevel")
                or "business"),
            recovery_mode=str(
                forwarded.get("resumeMode")
                or state.get("resumeMode")
                or "auto"),
        )


def agui_event(
    event_type: str,
    *,
    event_id: str = "",
    cursor: str = "",
    **payload: object,
) -> AGUIEvent:
    return AGUIEvent(
        event_type,
        payload,
        event_id=event_id,
        cursor=cursor,
    )


def _message(raw: Mapping[str, object]) -> AGUIMessage:
    metadata = raw.get("metadata")
    return AGUIMessage(
        id=str(raw.get("id") or ""),
        role=str(raw.get("role") or ""),
        content=_content_text(raw.get("content")),
        name=str(raw.get("name") or ""),
        metadata=metadata if isinstance(metadata, Mapping) else {},
    )


def _content_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return str(value.get("text") or value.get("content") or "")
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for item in value:
            if isinstance(item, Mapping):
                text = item.get("text")
                if text is not None:
                    parts.append(str(text))
            elif item is not None:
                parts.append(str(item))
        return "\n".join(parts)
    return ""


def _mapping_tuple(value: object) -> tuple[Mapping[str, object], ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(
        dict(item) for item in value if isinstance(item, Mapping))


def _strings(value: object) -> tuple[str, ...]:
    values: object
    if isinstance(value, str):
        values = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = value
    else:
        values = ()
    return tuple(str(item) for item in values if str(item))


def _int(value: object) -> int:
    try:
        return max(0, int(str(value))) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


__all__ = [
    "AGUI_CUSTOM",
    "AGUI_MESSAGES_SNAPSHOT",
    "AGUI_PROTOCOL_NAME",
    "AGUI_PROTOCOL_VERSION",
    "AGUI_RAW",
    "AGUI_RUN_ERROR",
    "AGUI_RUN_FINISHED",
    "AGUI_RUN_STARTED",
    "AGUI_STATE_DELTA",
    "AGUI_STATE_SNAPSHOT",
    "AGUI_STEP_FINISHED",
    "AGUI_STEP_STARTED",
    "AGUI_TEXT_MESSAGE_CONTENT",
    "AGUI_TEXT_MESSAGE_END",
    "AGUI_TEXT_MESSAGE_START",
    "AGUI_TOOL_CALL_ARGS",
    "AGUI_TOOL_CALL_END",
    "AGUI_TOOL_CALL_START",
    "AGUIEvent",
    "AGUIMessage",
    "AGUIRunInput",
    "agui_event",
]
