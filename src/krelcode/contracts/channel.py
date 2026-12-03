"""Provider-neutral Channel contracts for external Agent entrypoints."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol, Sequence

from .application import ApplicationRequest
from krelcode.contracts.identity import RuntimeIdentity
from .semantic_events import EventVisibility, SemanticCategory


class ChannelInputKind(str, Enum):
    MESSAGE = "message"
    COMMAND = "command"
    BUTTON = "button"
    APPROVAL = "approval"
    USER_INPUT = "user_input"
    ATTACHMENT = "attachment"
    CONTROL = "control"
    TASK_SELECT = "task_select"


class ChannelControlAction(str, Enum):
    STEER = "steer"
    INTERRUPT_ACTION = "interrupt_action"
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"


class ControlReceiptStatus(str, Enum):
    ACCEPTED = "accepted"
    INTERRUPTING = "interrupting"
    APPLIED = "applied"
    REJECTED = "rejected"


class ChannelOutputKind(str, Enum):
    TEXT = "text"
    PROGRESS = "progress"
    TOOL = "tool"
    STATE = "state"
    APPROVAL = "approval"
    ARTIFACT = "artifact"
    ERROR = "error"
    USAGE = "usage"
    CARD = "card"


@dataclass(frozen=True)
class ChannelCapabilities:
    supports_threads: bool = True
    supports_cards: bool = False
    supports_buttons: bool = False
    supports_markdown: bool = True
    supports_attachments: bool = True
    supports_artifacts: bool = True
    supports_streaming_edit: bool = False
    max_text_chars: int = 4_000
    max_attachment_bytes: int = 20 * 1024 * 1024
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "supports_threads",
            "supports_cards",
            "supports_buttons",
            "supports_markdown",
            "supports_attachments",
            "supports_artifacts",
            "supports_streaming_edit",
        ):
            object.__setattr__(self, name, bool(getattr(self, name)))
        object.__setattr__(
            self, "max_text_chars", max(128, int(self.max_text_chars)))
        object.__setattr__(
            self,
            "max_attachment_bytes",
            max(1, int(self.max_attachment_bytes)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ChannelIdentity:
    """One external sender before mapping to a platform RuntimeIdentity."""

    channel_id: str
    external_user_id: str
    tenant_id: str = ""
    organization_id: str = ""
    display_name: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "channel_id",
            "external_user_id",
            "tenant_id",
            "organization_id",
            "display_name",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.channel_id or not self.external_user_id:
            raise ValueError("ChannelIdentity 缺少 channel/user id")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ChannelThreadRef:
    channel_id: str
    thread_id: str
    parent_thread_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("channel_id", "thread_id", "parent_thread_id"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.channel_id or not self.thread_id:
            raise ValueError("ChannelThreadRef 缺少 channel/thread id")
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def key(self) -> str:
        return f"{self.channel_id}\x1f{self.thread_id}"


@dataclass(frozen=True)
class ChannelAttachment:
    name: str
    media_type: str = "application/octet-stream"
    size: int = 0
    uri: str = ""
    content_ref: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", str(self.name or "").strip())
        object.__setattr__(
            self,
            "media_type",
            str(self.media_type or "application/octet-stream"),
        )
        object.__setattr__(self, "size", max(0, int(self.size)))
        for name in ("uri", "content_ref"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ChannelInputEvent:
    thread: ChannelThreadRef
    sender: ChannelIdentity
    kind: ChannelInputKind | str
    text: str = ""
    command: str = ""
    arguments: str = ""
    request_id: str = ""
    decision: str = ""
    control: Optional[ChannelControlAction | str] = None
    attachments: tuple[ChannelAttachment, ...] = ()
    reply_to: str = ""
    event_id: str = ""
    idempotency_key: str = ""
    received_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", ChannelInputKind(self.kind))
        if self.control is not None:
            object.__setattr__(
                self, "control", ChannelControlAction(self.control))
        for name in (
            "text",
            "command",
            "arguments",
            "request_id",
            "decision",
            "reply_to",
            "event_id",
            "idempotency_key",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.event_id:
            object.__setattr__(
                self, "event_id", f"channel-event-{uuid.uuid4().hex}")
        object.__setattr__(
            self, "attachments", tuple(self.attachments))
        object.__setattr__(
            self, "received_at", max(0.0, float(self.received_at)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ChannelBinding:
    """References owned by Channel; authoritative task state remains elsewhere."""

    thread: ChannelThreadRef
    principal: RuntimeIdentity
    session_id: str = ""
    active_task_id: str = ""
    event_cursor: str = ""
    capabilities: ChannelCapabilities = field(
        default_factory=ChannelCapabilities)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("session_id", "active_task_id", "event_cursor"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self,
            "updated_at",
            max(self.created_at, float(self.updated_at)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def with_task(
        self,
        task_id: str,
        *,
        session_id: str = "",
        source_event_id: str = "",
    ) -> "ChannelBinding":
        metadata = dict(self.metadata)
        if source_event_id:
            metadata["last_input_event_id"] = str(source_event_id)
        if self.active_task_id:
            metadata["last_task_id"] = self.active_task_id
        return ChannelBinding(
            thread=self.thread,
            principal=self.principal,
            session_id=session_id or self.session_id,
            active_task_id=task_id,
            event_cursor="",
            capabilities=self.capabilities,
            created_at=self.created_at,
            updated_at=time.time(),
            metadata=metadata,
        )

    def with_input_event(self, event_id: str) -> "ChannelBinding":
        metadata = dict(self.metadata)
        if event_id:
            metadata["last_input_event_id"] = str(event_id)
        return ChannelBinding(
            thread=self.thread,
            principal=self.principal,
            session_id=self.session_id,
            active_task_id=self.active_task_id,
            event_cursor=self.event_cursor,
            capabilities=self.capabilities,
            created_at=self.created_at,
            updated_at=time.time(),
            metadata=metadata,
        )

    def with_capabilities(
        self,
        capabilities: ChannelCapabilities,
    ) -> "ChannelBinding":
        return ChannelBinding(
            thread=self.thread,
            principal=self.principal,
            session_id=self.session_id,
            active_task_id=self.active_task_id,
            event_cursor=self.event_cursor,
            capabilities=capabilities,
            created_at=self.created_at,
            updated_at=time.time(),
            metadata=self.metadata,
        )

    def with_acknowledged_cursor(
        self,
        *,
        task_id: str,
        cursor: int,
        event_id: str = "",
    ) -> "ChannelBinding":
        metadata = {
            **dict(self.metadata),
            "acknowledged_task_id": str(task_id),
            "acknowledged_cursor": str(max(0, int(cursor))),
        }
        if event_id:
            metadata["acknowledged_event_id"] = str(event_id)
        return ChannelBinding(
            thread=self.thread,
            principal=self.principal,
            session_id=self.session_id,
            active_task_id=self.active_task_id,
            event_cursor=self.event_cursor,
            capabilities=self.capabilities,
            created_at=self.created_at,
            updated_at=time.time(),
            metadata=metadata,
        )

    def acknowledged_cursor(self, task_id: str) -> int:
        if str(self.metadata.get("acknowledged_task_id") or "") != task_id:
            return 0
        try:
            return max(
                0, int(str(self.metadata.get("acknowledged_cursor") or 0)))
        except ValueError:
            return 0

    def has_acknowledged_cursor(self, task_id: str) -> bool:
        return (
            str(self.metadata.get("acknowledged_task_id") or "") == task_id
            and "acknowledged_cursor" in self.metadata
        )

    def with_cursor(self, cursor: str) -> "ChannelBinding":
        return ChannelBinding(
            thread=self.thread,
            principal=self.principal,
            session_id=self.session_id,
            active_task_id=self.active_task_id,
            event_cursor=str(cursor or ""),
            capabilities=self.capabilities,
            created_at=self.created_at,
            updated_at=time.time(),
            metadata=self.metadata,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "channel_id": self.thread.channel_id,
            "thread_id": self.thread.thread_id,
            "parent_thread_id": self.thread.parent_thread_id,
            "thread_metadata": dict(self.thread.metadata),
            "principal_id": self.principal.principal_id,
            "tenant_id": self.principal.tenant_id,
            "organization_id": self.principal.organization_id,
            "session_id": self.session_id,
            "active_task_id": self.active_task_id,
            "event_cursor": self.event_cursor,
            "capabilities": {
                "supports_threads": self.capabilities.supports_threads,
                "supports_cards": self.capabilities.supports_cards,
                "supports_buttons": self.capabilities.supports_buttons,
                "supports_markdown": self.capabilities.supports_markdown,
                "supports_attachments": self.capabilities.supports_attachments,
                "supports_artifacts": self.capabilities.supports_artifacts,
                "supports_streaming_edit": (
                    self.capabilities.supports_streaming_edit),
                "max_text_chars": self.capabilities.max_text_chars,
                "max_attachment_bytes": (
                    self.capabilities.max_attachment_bytes),
                "metadata": dict(self.capabilities.metadata),
            },
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> "ChannelBinding":
        raw_caps = raw.get("capabilities")
        caps = raw_caps if isinstance(raw_caps, Mapping) else {}
        thread_metadata = raw.get("thread_metadata")
        principal = RuntimeIdentity(
            principal_id=str(raw.get("principal_id") or "local"),
            tenant_id=str(raw.get("tenant_id") or "local"),
            organization_id=str(raw.get("organization_id") or ""),
            auth_method="channel",
        )
        return cls(
            thread=ChannelThreadRef(
                channel_id=str(raw.get("channel_id") or ""),
                thread_id=str(raw.get("thread_id") or ""),
                parent_thread_id=str(raw.get("parent_thread_id") or ""),
                metadata=(
                    dict(thread_metadata)
                    if isinstance(thread_metadata, Mapping) else {}),
            ),
            principal=principal,
            session_id=str(raw.get("session_id") or ""),
            active_task_id=str(raw.get("active_task_id") or ""),
            event_cursor=str(raw.get("event_cursor") or ""),
            capabilities=ChannelCapabilities(
                supports_threads=bool(caps.get("supports_threads", True)),
                supports_cards=bool(caps.get("supports_cards", False)),
                supports_buttons=bool(caps.get("supports_buttons", False)),
                supports_markdown=bool(caps.get("supports_markdown", True)),
                supports_attachments=bool(
                    caps.get("supports_attachments", True)),
                supports_artifacts=bool(caps.get("supports_artifacts", True)),
                supports_streaming_edit=bool(
                    caps.get("supports_streaming_edit", False)),
                max_text_chars=int(caps.get("max_text_chars", 4_000)),
                max_attachment_bytes=int(
                    caps.get("max_attachment_bytes", 20 * 1024 * 1024)),
                metadata=(
                    dict(caps.get("metadata") or {})
                    if isinstance(caps.get("metadata"), Mapping) else {}),
            ),
            created_at=_float(raw.get("created_at"), 0.0),
            updated_at=_float(raw.get("updated_at"), 0.0),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class ChannelPolicy:
    allowed_input_kinds: tuple[ChannelInputKind, ...] = tuple(ChannelInputKind)
    max_input_chars: int = 20_000
    max_output_chars: int = 4_000
    max_attachments: int = 8
    rate_limit_events: int = 60
    rate_limit_window_seconds: float = 60.0
    allow_cross_channel_continuation: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "allowed_input_kinds",
            tuple(ChannelInputKind(item) for item in self.allowed_input_kinds),
        )
        for name in (
            "max_input_chars",
            "max_output_chars",
            "max_attachments",
            "rate_limit_events",
        ):
            object.__setattr__(
                self, name, max(1, int(getattr(self, name))))
        object.__setattr__(
            self,
            "rate_limit_window_seconds",
            max(0.1, float(self.rate_limit_window_seconds)),
        )
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ChannelOutputEvent:
    thread: ChannelThreadRef
    kind: ChannelOutputKind | str
    text: str = ""
    category: SemanticCategory | str = SemanticCategory.INTERNAL
    visibility: EventVisibility | str = EventVisibility.USER
    event_id: str = ""
    reply_to: str = ""
    payload: Mapping[str, object] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", ChannelOutputKind(self.kind))
        object.__setattr__(
            self, "category", SemanticCategory(self.category))
        object.__setattr__(
            self, "visibility", EventVisibility(self.visibility))
        for name in ("text", "event_id", "reply_to"):
            object.__setattr__(
                self, name, str(getattr(self, name) or ""))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "payload", MappingProxyType(dict(self.payload)))


@dataclass(frozen=True)
class ChannelNormalizedInput:
    binding: ChannelBinding
    event: ChannelInputEvent
    application: ApplicationRequest
    text: str = ""
    delivery: str = "steer"
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "text", str(self.text or ""))
        object.__setattr__(self, "delivery", str(self.delivery or "steer"))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ChannelDeliveryReceipt:
    delivered: bool
    external_message_id: str = ""
    error: str = ""
    retryable: bool = False
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "delivered", bool(self.delivered))
        for name in ("external_message_id", "error"):
            object.__setattr__(
                self, name, str(getattr(self, name) or ""))
        object.__setattr__(self, "retryable", bool(self.retryable))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class ControlReceipt:
    request_id: str
    task_id: str
    action: ChannelControlAction | str
    status: ControlReceiptStatus | str
    accepted: bool
    detail: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("request_id", "task_id", "detail"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(
            self, "action", ChannelControlAction(self.action))
        object.__setattr__(
            self, "status", ControlReceiptStatus(self.status))
        object.__setattr__(self, "accepted", bool(self.accepted))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "requestId": self.request_id,
            "taskId": self.task_id,
            "action": ChannelControlAction(self.action).value,
            "status": ControlReceiptStatus(self.status).value,
            "accepted": self.accepted,
            "detail": self.detail,
            "metadata": dict(self.metadata),
        }


class ChannelIdentityResolverPort(Protocol):
    def resolve(self, identity: ChannelIdentity) -> RuntimeIdentity: ...


class ChannelBindingStorePort(Protocol):
    def ensure(
        self,
        thread: ChannelThreadRef,
        *,
        principal: RuntimeIdentity,
        capabilities: ChannelCapabilities,
        session_id: str = "",
    ) -> ChannelBinding: ...

    def get(
        self,
        thread: ChannelThreadRef,
    ) -> Optional[ChannelBinding]: ...

    def save(self, binding: ChannelBinding) -> ChannelBinding: ...

    def processed(self, event_id: str) -> bool: ...

    def mark_processed(self, event_id: str) -> None: ...

    def rebind_thread(
        self,
        source: ChannelThreadRef,
        target: ChannelThreadRef,
        *,
        capabilities: ChannelCapabilities,
    ) -> ChannelBinding: ...


class ChannelTaskPort(Protocol):
    async def submit(
        self,
        request: ApplicationRequest,
        binding: ChannelBinding,
        event: ChannelInputEvent,
    ) -> tuple[str, str]: ...

    async def steer(
        self,
        task_id: str,
        text: str,
        *,
        images: Sequence[object] = (),
    ) -> None: ...

    async def control(
        self,
        task_id: str,
        action: ChannelControlAction | str,
    ) -> bool: ...

    async def resolve_approval(
        self,
        task_id: str,
        request_id: str,
        decision: str,
    ) -> bool: ...

    async def resolve_user_input(
        self,
        task_id: str,
        request_id: str,
        content: str,
        *,
        action: str = "submit",
    ) -> bool: ...


class ChannelTaskEventPort(ChannelTaskPort, Protocol):
    """A Channel task port with durable event replay and state inspection."""

    async def events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]: ...

    async def inspect(self, task_id: str) -> Mapping[str, object]: ...


class ChannelDeliveryPort(Protocol):
    async def deliver(
        self,
        binding: ChannelBinding,
        output: ChannelOutputEvent,
    ) -> ChannelDeliveryReceipt: ...


class ChannelAuditPort(Protocol):
    def record(
        self,
        event_type: str,
        data: Mapping[str, object],
    ) -> None: ...


def _float(value: object, default: float) -> float:
    try:
        return float(str(value)) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _mapping(value: object) -> Mapping[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


__all__ = [
    "ChannelAttachment",
    "ChannelAuditPort",
    "ChannelBinding",
    "ChannelBindingStorePort",
    "ChannelCapabilities",
    "ChannelControlAction",
    "ChannelDeliveryPort",
    "ChannelDeliveryReceipt",
    "ChannelIdentity",
    "ChannelIdentityResolverPort",
    "ChannelInputEvent",
    "ChannelInputKind",
    "ChannelNormalizedInput",
    "ChannelOutputEvent",
    "ChannelOutputKind",
    "ChannelPolicy",
    "ChannelTaskPort",
    "ChannelTaskEventPort",
    "ChannelThreadRef",
    "ControlReceipt",
    "ControlReceiptStatus",
]
