"""Protocol-neutral communication semantics and negotiation contracts."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Sequence


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[object] = (value,)
    elif isinstance(value, (list, tuple, set, frozenset)):
        values = tuple(value)
    else:
        values = ()
    return tuple(dict.fromkeys(
        str(item).strip() for item in values if str(item).strip()))


def _mapping(value: object) -> Mapping[str, object]:
    return MappingProxyType(
        dict(value) if isinstance(value, Mapping) else {})


class CommunicationSemantics(str, Enum):
    REQUEST_RESPONSE = "s1_request_response"
    REQUEST_STREAM = "s2_request_stream"
    TASK_HANDLE = "s3_task_handle"
    PERSISTENT_CHANNEL = "s4_persistent_channel"

    @property
    def level(self) -> int:
        return {
            CommunicationSemantics.REQUEST_RESPONSE: 1,
            CommunicationSemantics.REQUEST_STREAM: 2,
            CommunicationSemantics.TASK_HANDLE: 3,
            CommunicationSemantics.PERSISTENT_CHANNEL: 4,
        }[self]


class CommunicationOrderScope(str, Enum):
    NONE = "none"
    TASK = "task"
    SESSION = "session"
    CONTEXT = "context"

    @property
    def level(self) -> int:
        return {
            CommunicationOrderScope.NONE: 0,
            CommunicationOrderScope.TASK: 1,
            CommunicationOrderScope.SESSION: 2,
            CommunicationOrderScope.CONTEXT: 3,
        }[self]


class CommunicationDelivery(str, Enum):
    AT_MOST_ONCE = "at_most_once"
    AT_LEAST_ONCE = "at_least_once"


class CommunicationCursorMode(str, Enum):
    NONE = "none"
    TASK_SEQUENCE = "task_sequence"
    SESSION_SEQUENCE = "session_sequence"


class CommunicationBackpressureMode(str, Enum):
    NONE = "none"
    REJECT = "reject"
    RETRY_AFTER = "retry_after"
    QUEUE_FLOW_CONTROL = "queue_flow_control"


class CommunicationGapStatus(str, Enum):
    NONE = "none"
    HISTORY_UNAVAILABLE = "history_unavailable"
    UNKNOWN = "unknown"


class TransportDisposition(str, Enum):
    ACCEPTED = "accepted"
    DELIVERED = "delivered"
    DUPLICATE = "duplicate"
    THROTTLED = "throttled"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class TransportBackpressure:
    mode: CommunicationBackpressureMode | str = (
        CommunicationBackpressureMode.NONE)
    reason_code: str = ""
    retry_after_seconds: float = 0.0
    queue_depth_known: bool = False
    queue_depth: int = 0
    capacity_known: bool = False
    max_inflight: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "mode", CommunicationBackpressureMode(
            self.mode))
        object.__setattr__(
            self, "reason_code", str(self.reason_code or "").strip())
        object.__setattr__(
            self, "retry_after_seconds",
            max(0.0, float(self.retry_after_seconds)))
        object.__setattr__(
            self, "queue_depth_known", bool(self.queue_depth_known))
        object.__setattr__(
            self, "queue_depth", max(0, int(self.queue_depth)))
        object.__setattr__(
            self, "capacity_known", bool(self.capacity_known))
        object.__setattr__(
            self, "max_inflight", max(0, int(self.max_inflight)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    @property
    def observed(self) -> bool:
        return self.mode is not CommunicationBackpressureMode.NONE

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": CommunicationBackpressureMode(self.mode).value,
            "reason_code": self.reason_code,
            "retry_after_seconds": self.retry_after_seconds,
            "queue_depth_known": self.queue_depth_known,
            "queue_depth": self.queue_depth,
            "capacity_known": self.capacity_known,
            "max_inflight": self.max_inflight,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "TransportBackpressure":
        return cls(
            mode=str(raw.get("mode") or "none"),
            reason_code=str(raw.get("reason_code") or ""),
            retry_after_seconds=float(
                str(raw.get("retry_after_seconds") or 0.0)),
            queue_depth_known=bool(
                raw.get("queue_depth_known", False)),
            queue_depth=int(str(raw.get("queue_depth") or 0)),
            capacity_known=bool(raw.get("capacity_known", False)),
            max_inflight=int(str(raw.get("max_inflight") or 0)),
            metadata=_mapping(raw.get("metadata")),
        )


@dataclass(frozen=True)
class CommunicationContract:
    contract_id: str = "krelcode.default-task"
    version: int = 1
    semantics: CommunicationSemantics | str = (
        CommunicationSemantics.TASK_HANDLE)
    order_scope: CommunicationOrderScope | str = (
        CommunicationOrderScope.TASK)
    delivery: CommunicationDelivery | str = (
        CommunicationDelivery.AT_LEAST_ONCE)
    dedup_scope: str = "task"
    cursor_mode: CommunicationCursorMode | str = (
        CommunicationCursorMode.TASK_SEQUENCE)
    task_retention_seconds: float = 0.0
    event_retention_seconds: float = 0.0
    callback_ttl_seconds: float = 0.0
    supports_snapshot: bool = False
    backpressure_mode: CommunicationBackpressureMode | str = (
        CommunicationBackpressureMode.RETRY_AFTER)
    max_inflight: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "contract_id",
            str(self.contract_id or "krelcode.default-task").strip())
        object.__setattr__(self, "version", max(1, int(self.version)))
        object.__setattr__(
            self, "semantics", CommunicationSemantics(self.semantics))
        object.__setattr__(
            self, "order_scope", CommunicationOrderScope(self.order_scope))
        object.__setattr__(
            self, "delivery", CommunicationDelivery(self.delivery))
        object.__setattr__(
            self, "dedup_scope", str(self.dedup_scope or "").strip())
        object.__setattr__(
            self, "cursor_mode", CommunicationCursorMode(self.cursor_mode))
        for name in (
            "task_retention_seconds",
            "event_retention_seconds",
            "callback_ttl_seconds",
        ):
            object.__setattr__(
                self, name, max(0.0, float(getattr(self, name))))
        object.__setattr__(
            self, "supports_snapshot", bool(self.supports_snapshot))
        object.__setattr__(
            self,
            "backpressure_mode",
            CommunicationBackpressureMode(self.backpressure_mode),
        )
        object.__setattr__(
            self, "max_inflight", max(0, int(self.max_inflight)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    @property
    def digest(self) -> str:
        return hashlib.sha256(json.dumps(
            self.to_dict(include_digest=False),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")).hexdigest()

    def to_dict(self, *, include_digest: bool = True) -> dict[str, object]:
        payload: dict[str, object] = {
            "contract_id": self.contract_id,
            "version": self.version,
            "semantics": CommunicationSemantics(self.semantics).value,
            "order_scope": CommunicationOrderScope(self.order_scope).value,
            "delivery": CommunicationDelivery(self.delivery).value,
            "dedup_scope": self.dedup_scope,
            "cursor_mode": CommunicationCursorMode(self.cursor_mode).value,
            "task_retention_seconds": self.task_retention_seconds,
            "event_retention_seconds": self.event_retention_seconds,
            "callback_ttl_seconds": self.callback_ttl_seconds,
            "supports_snapshot": self.supports_snapshot,
            "backpressure_mode": CommunicationBackpressureMode(
                self.backpressure_mode).value,
            "max_inflight": self.max_inflight,
            "metadata": dict(self.metadata),
        }
        if include_digest:
            payload["digest"] = self.digest
        return payload

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object] | None,
    ) -> "CommunicationContract":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            contract_id=str(
                value.get("contract_id") or "krelcode.default-task"),
            version=int(str(value.get("version") or 1)),
            semantics=str(
                value.get("semantics") or "s3_task_handle"),
            order_scope=str(value.get("order_scope") or "task"),
            delivery=str(value.get("delivery") or "at_least_once"),
            dedup_scope=str(value.get("dedup_scope") or "task"),
            cursor_mode=str(
                value.get("cursor_mode") or "task_sequence"),
            task_retention_seconds=float(
                str(value.get("task_retention_seconds") or 0.0)),
            event_retention_seconds=float(
                str(value.get("event_retention_seconds") or 0.0)),
            callback_ttl_seconds=float(
                str(value.get("callback_ttl_seconds") or 0.0)),
            supports_snapshot=bool(value.get("supports_snapshot", False)),
            backpressure_mode=str(
                value.get("backpressure_mode") or "retry_after"),
            max_inflight=int(str(value.get("max_inflight") or 0)),
            metadata=_mapping(value.get("metadata")),
        )


@dataclass(frozen=True)
class CommunicationNegotiation:
    requested_contract: CommunicationContract
    remote_contract: CommunicationContract
    effective_contract: CommunicationContract
    compatible: bool
    reasons: tuple[str, ...] = ()
    selected_update_mode: str = ""
    negotiated_at: float = field(default_factory=time.time)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "compatible", bool(self.compatible))
        object.__setattr__(self, "reasons", _strings(self.reasons))
        object.__setattr__(
            self,
            "selected_update_mode",
            str(self.selected_update_mode or "").strip(),
        )
        object.__setattr__(
            self, "negotiated_at", max(0.0, float(self.negotiated_at)))
        object.__setattr__(self, "metadata", _mapping(self.metadata))

    def to_dict(self) -> dict[str, object]:
        return {
            "requested_contract": self.requested_contract.to_dict(),
            "remote_contract": self.remote_contract.to_dict(),
            "effective_contract": self.effective_contract.to_dict(),
            "compatible": self.compatible,
            "reasons": list(self.reasons),
            "selected_update_mode": self.selected_update_mode,
            "negotiated_at": self.negotiated_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object] | None,
    ) -> "CommunicationNegotiation":
        value = raw if isinstance(raw, Mapping) else {}
        return cls(
            requested_contract=CommunicationContract.from_dict(
                _mapping(value.get("requested_contract"))),
            remote_contract=CommunicationContract.from_dict(
                _mapping(value.get("remote_contract"))),
            effective_contract=CommunicationContract.from_dict(
                _mapping(value.get("effective_contract"))),
            compatible=bool(value.get("compatible", False)),
            reasons=_strings(value.get("reasons")),
            selected_update_mode=str(
                value.get("selected_update_mode") or ""),
            negotiated_at=float(str(value.get("negotiated_at") or 0.0)),
            metadata=_mapping(value.get("metadata")),
        )








__all__ = [
    "CommunicationBackpressureMode",
    "CommunicationContract",
    "CommunicationCursorMode",
    "CommunicationDelivery",
    "CommunicationGapStatus",
    "CommunicationNegotiation",
    "CommunicationOrderScope",
    "CommunicationSemantics",
    "TransportBackpressure",
    "TransportDisposition",
]
