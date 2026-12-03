"""Team message transport and delivery contracts."""
from __future__ import annotations
import time
from uuid import uuid4
from dataclasses import dataclass, field, replace
from typing import Mapping, Sequence
from .communication import (
    TransportBackpressure,
    TransportDisposition,
)
from .team_governance import (
    TeamTraceContext,
)

from .team_governance import (
    AuthorityBoundaryRef,
    AuthorityIntersection,
    TeamObservabilityPolicy,
    TeamTraceContext,
    WorkItemAuthoritySnapshot,
)
from .team_primitives import (
    _mapping,
    _strings,
)
from .team_enums import (
    TeamMessageDeliveryStatus,
    TeamMessageKind,
    TeamMessageVisibility,
)


@dataclass(frozen=True)
class TeamMessageTransportReceipt:
    receipt_id: str = ""
    disposition: TransportDisposition | str = TransportDisposition.DELIVERED
    backpressure: TransportBackpressure = field(
        default_factory=TransportBackpressure)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "receipt_id", str(self.receipt_id or "").strip())
        object.__setattr__(
            self, "disposition", TransportDisposition(self.disposition))
        backpressure = self.backpressure
        if isinstance(backpressure, Mapping):
            backpressure = TransportBackpressure.from_dict(backpressure)
        if not isinstance(backpressure, TransportBackpressure):
            raise TypeError(
                "TeamMessageTransportReceipt.backpressure 类型无效")
        object.__setattr__(self, "backpressure", backpressure)
        object.__setattr__(
            self, "metadata", _mapping(self.metadata))

    @property
    def accepted(self) -> bool:
        return self.disposition in {
            TransportDisposition.ACCEPTED,
            TransportDisposition.DELIVERED,
            TransportDisposition.DUPLICATE,
        }

    @property
    def delivered(self) -> bool:
        return self.disposition in {
            TransportDisposition.DELIVERED,
            TransportDisposition.DUPLICATE,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "receipt_id": self.receipt_id,
            "disposition": TransportDisposition(self.disposition).value,
            "backpressure": self.backpressure.to_dict(),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "TeamMessageTransportReceipt":
        return cls(
            receipt_id=str(raw.get("receipt_id") or ""),
            disposition=str(raw.get("disposition") or "unknown"),
            backpressure=TransportBackpressure.from_dict(
                _mapping(raw.get("backpressure"))),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class TeamMessage:
    message_id: str
    team_id: str
    sender_member_id: str
    recipient_member_id: str
    kind: TeamMessageKind | str
    payload: Mapping[str, object] = field(default_factory=dict)
    work_item_id: str = ""
    thread_id: str = ""
    visibility: TeamMessageVisibility | str = TeamMessageVisibility.TEAM
    visible_member_ids: tuple[str, ...] = ()
    interface_id: str = ""
    state_ref: str = ""
    artifact_refs: tuple[str, ...] = ()
    revision_ids: tuple[str, ...] = ()
    authority_effect: str = "none"
    deduplication_key: str = ""
    delivery_status: TeamMessageDeliveryStatus | str = (
        TeamMessageDeliveryStatus.PENDING)
    delivery_attempt: int = 0
    transport_receipt_id: str = ""
    transport_receipt: TeamMessageTransportReceipt | None = None
    retry_at: float = 0.0
    last_error: str = ""
    delivered_at: float = 0.0
    acknowledged_at: float = 0.0
    trace_context: TeamTraceContext | None = None
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "message_id",
            str(self.message_id or f"team-message-{uuid4().hex[:18]}"),
        )
        for name in (
            "message_id", "team_id", "sender_member_id",
            "recipient_member_id", "work_item_id", "thread_id",
            "interface_id", "state_ref", "authority_effect",
            "deduplication_key", "transport_receipt_id", "last_error",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "kind", TeamMessageKind(self.kind))
        object.__setattr__(
            self, "visibility", TeamMessageVisibility(self.visibility))
        object.__setattr__(
            self,
            "delivery_status",
            TeamMessageDeliveryStatus(self.delivery_status),
        )
        receipt = self.transport_receipt
        if isinstance(receipt, Mapping):
            receipt = TeamMessageTransportReceipt.from_dict(receipt)
        if receipt is not None and not isinstance(
            receipt, TeamMessageTransportReceipt
        ):
            raise TypeError("TeamMessage.transport_receipt 类型无效")
        object.__setattr__(self, "transport_receipt", receipt)
        if not self.team_id or not self.recipient_member_id:
            raise ValueError("TeamMessage 缺少 team/recipient")
        object.__setattr__(self, "payload", _mapping(self.payload))
        object.__setattr__(
            self, "visible_member_ids", _strings(self.visible_member_ids))
        object.__setattr__(
            self, "artifact_refs", _strings(self.artifact_refs))
        object.__setattr__(
            self, "revision_ids", _strings(self.revision_ids))
        object.__setattr__(
            self, "delivered_at", max(0.0, float(self.delivered_at)))
        object.__setattr__(
            self, "delivery_attempt",
            max(0, int(self.delivery_attempt)))
        object.__setattr__(
            self, "retry_at", max(0.0, float(self.retry_at)))
        object.__setattr__(
            self, "acknowledged_at",
            max(0.0, float(self.acknowledged_at)))
        trace_context = self.trace_context
        if isinstance(trace_context, Mapping):
            trace_context = TeamTraceContext.from_dict(trace_context)
        if trace_context is not None and not isinstance(
            trace_context, TeamTraceContext
        ):
            raise TypeError("TeamMessage.trace_context 类型无效")
        object.__setattr__(self, "trace_context", trace_context)
        if (
            self.delivery_status is TeamMessageDeliveryStatus.PENDING
            and self.delivered_at > 0.0
        ):
            object.__setattr__(
                self,
                "delivery_status",
                TeamMessageDeliveryStatus.DELIVERED,
            )
            object.__setattr__(
                self,
                "acknowledged_at",
                self.acknowledged_at or self.delivered_at,
            )
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))

    @property
    def pending(self) -> bool:
        return self.delivery_status not in {
            TeamMessageDeliveryStatus.DELIVERED,
            TeamMessageDeliveryStatus.DEAD_LETTER,
        }

    def begin_delivery(self) -> "TeamMessage":
        return replace(
            self,
            delivery_status=TeamMessageDeliveryStatus.DELIVERING,
            delivery_attempt=self.delivery_attempt + 1,
            retry_at=0.0,
            last_error="",
            delivered_at=0.0,
            acknowledged_at=0.0,
            transport_receipt=None,
        )

    def mark_delivered(
        self,
        receipt_id: str | TeamMessageTransportReceipt = "",
        *,
        now: float | None = None,
    ) -> "TeamMessage":
        current = time.time() if now is None else float(now)
        receipt = (
            receipt_id
            if isinstance(receipt_id, TeamMessageTransportReceipt)
            else TeamMessageTransportReceipt(
                receipt_id=receipt_id,
                disposition=TransportDisposition.DELIVERED,
            )
        )
        return replace(
            self,
            delivery_status=TeamMessageDeliveryStatus.DELIVERED,
            transport_receipt_id=receipt.receipt_id,
            transport_receipt=receipt,
            delivered_at=current,
            acknowledged_at=current,
            retry_at=0.0,
            last_error="",
        )

    def mark_delivery_failed(
        self,
        error: str,
        *,
        retry_at: float,
        max_attempts: int,
        receipt: TeamMessageTransportReceipt | None = None,
    ) -> "TeamMessage":
        dead = self.delivery_attempt >= max(1, int(max_attempts))
        return replace(
            self,
            delivery_status=(
                TeamMessageDeliveryStatus.DEAD_LETTER
                if dead else TeamMessageDeliveryStatus.RETRY_WAIT
            ),
            retry_at=0.0 if dead else max(0.0, float(retry_at)),
            last_error=str(error or "delivery failed"),
            transport_receipt_id=(
                receipt.receipt_id if receipt is not None else ""),
            transport_receipt=receipt,
            delivered_at=0.0,
            acknowledged_at=0.0,
        )

    def mark_delivery_rejected(
        self,
        error: str,
        *,
        receipt: TeamMessageTransportReceipt | None = None,
    ) -> "TeamMessage":
        return replace(
            self,
            delivery_status=TeamMessageDeliveryStatus.DEAD_LETTER,
            retry_at=0.0,
            last_error=str(error or "delivery rejected"),
            transport_receipt_id=(
                receipt.receipt_id if receipt is not None else ""),
            transport_receipt=receipt,
            delivered_at=0.0,
            acknowledged_at=0.0,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "message_id": self.message_id,
            "team_id": self.team_id,
            "sender_member_id": self.sender_member_id,
            "recipient_member_id": self.recipient_member_id,
            "kind": TeamMessageKind(self.kind).value,
            "payload": dict(self.payload),
            "work_item_id": self.work_item_id,
            "thread_id": self.thread_id,
            "visibility": TeamMessageVisibility(self.visibility).value,
            "visible_member_ids": list(self.visible_member_ids),
            "interface_id": self.interface_id,
            "state_ref": self.state_ref,
            "artifact_refs": list(self.artifact_refs),
            "revision_ids": list(self.revision_ids),
            "authority_effect": self.authority_effect,
            "deduplication_key": self.deduplication_key,
            "delivery_status": TeamMessageDeliveryStatus(
                self.delivery_status).value,
            "delivery_attempt": self.delivery_attempt,
            "transport_receipt_id": self.transport_receipt_id,
            "transport_receipt": (
                self.transport_receipt.to_dict()
                if self.transport_receipt is not None else None),
            "retry_at": self.retry_at,
            "last_error": self.last_error,
            "delivered_at": self.delivered_at,
            "acknowledged_at": self.acknowledged_at,
            "trace_context": (
                self.trace_context.to_dict()
                if self.trace_context is not None else None),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TeamMessage":
        trace_raw = raw.get("trace_context")
        receipt_raw = raw.get("transport_receipt")
        return cls(
            message_id=str(raw.get("message_id") or ""),
            team_id=str(raw.get("team_id") or ""),
            sender_member_id=str(raw.get("sender_member_id") or ""),
            recipient_member_id=str(raw.get("recipient_member_id") or ""),
            kind=str(raw.get("kind") or "status"),
            payload=_mapping(raw.get("payload")),
            work_item_id=str(raw.get("work_item_id") or ""),
            thread_id=str(raw.get("thread_id") or ""),
            visibility=str(raw.get("visibility") or "team"),
            visible_member_ids=_strings(raw.get("visible_member_ids")),
            interface_id=str(raw.get("interface_id") or ""),
            state_ref=str(raw.get("state_ref") or ""),
            artifact_refs=_strings(raw.get("artifact_refs")),
            revision_ids=_strings(raw.get("revision_ids")),
            authority_effect=str(raw.get("authority_effect") or "none"),
            deduplication_key=str(raw.get("deduplication_key") or ""),
            delivery_status=str(raw.get("delivery_status") or "pending"),
            delivery_attempt=int(
                str(raw.get("delivery_attempt") or 0)),
            transport_receipt_id=str(
                raw.get("transport_receipt_id") or ""),
            transport_receipt=(
                TeamMessageTransportReceipt.from_dict(receipt_raw)
                if isinstance(receipt_raw, Mapping) else None),
            retry_at=float(str(raw.get("retry_at") or 0.0)),
            last_error=str(raw.get("last_error") or ""),
            delivered_at=float(str(raw.get("delivered_at") or 0.0)),
            acknowledged_at=float(
                str(raw.get("acknowledged_at") or 0.0)),
            trace_context=(
                TeamTraceContext.from_dict(trace_raw)
                if isinstance(trace_raw, Mapping) else None),
            created_at=float(str(raw.get("created_at") or 0.0)),
        )


__all__ = [
    "TeamMessage",
    "TeamMessageTransportReceipt",
]
