"""Atomic single-use approval grant consumption contracts."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Optional, Protocol


class ApprovalGrantConsumptionStatus(str, Enum):
    RESERVED = "reserved"
    CONSUMED = "consumed"
    RELEASED = "released"
    UNKNOWN_HOLD = "unknown_hold"


@dataclass(frozen=True)
class ApprovalGrantConsumption:
    consumption_id: str
    grant_id: str
    case_id: str
    action_id: str
    idempotency_key: str
    status: ApprovalGrantConsumptionStatus | str = (
        ApprovalGrantConsumptionStatus.RESERVED)
    reserved_at: float = field(default_factory=time.time)
    settled_at: Optional[float] = None
    result_digest: str = ""
    side_effect_status: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "consumption_id",
            "grant_id",
            "case_id",
            "action_id",
            "idempotency_key",
            "result_digest",
            "side_effect_status",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if (
            not self.consumption_id
            or not self.grant_id
            or not self.action_id
            or not self.idempotency_key
        ):
            raise ValueError(
                "ApprovalGrantConsumption 缺少 consumption/grant/"
                "action/idempotency")
        object.__setattr__(
            self,
            "status",
            ApprovalGrantConsumptionStatus(self.status),
        )
        object.__setattr__(
            self, "reserved_at", max(0.0, float(self.reserved_at)))
        if self.settled_at is not None:
            object.__setattr__(
                self, "settled_at", float(self.settled_at))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "consumption_id": self.consumption_id,
            "grant_id": self.grant_id,
            "case_id": self.case_id,
            "action_id": self.action_id,
            "idempotency_key": self.idempotency_key,
            "status": ApprovalGrantConsumptionStatus(self.status).value,
            "reserved_at": self.reserved_at,
            "settled_at": self.settled_at,
            "result_digest": self.result_digest,
            "side_effect_status": self.side_effect_status,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
    ) -> "ApprovalGrantConsumption":
        metadata = raw.get("metadata")
        return cls(
            consumption_id=str(raw.get("consumption_id") or ""),
            grant_id=str(raw.get("grant_id") or ""),
            case_id=str(raw.get("case_id") or ""),
            action_id=str(raw.get("action_id") or ""),
            idempotency_key=str(raw.get("idempotency_key") or ""),
            status=str(raw.get("status") or "reserved"),
            reserved_at=float(str(raw.get("reserved_at") or 0.0)),
            settled_at=(
                float(str(raw.get("settled_at")))
                if raw.get("settled_at") is not None else None
            ),
            result_digest=str(raw.get("result_digest") or ""),
            side_effect_status=str(
                raw.get("side_effect_status") or ""),
            metadata=metadata if isinstance(metadata, Mapping) else {},
        )


class ApprovalConsumptionConflict(RuntimeError):
    """A one-time grant was already bound to another action or call."""


class ApprovalConsumptionStoreError(RuntimeError):
    """Durable approval consumption state could not be trusted."""


class ApprovalGrantConsumptionStorePort(Protocol):
    def reserve(
        self,
        *,
        grant_id: str,
        case_id: str,
        action_id: str,
        idempotency_key: str,
        metadata: Mapping[str, object] | None = None,
    ) -> ApprovalGrantConsumption: ...

    def settle(
        self,
        grant_id: str,
        *,
        status: ApprovalGrantConsumptionStatus | str,
        result_digest: str = "",
        side_effect_status: str = "",
    ) -> ApprovalGrantConsumption: ...

    def get(self, grant_id: str) -> ApprovalGrantConsumption | None: ...

    def for_action(self, action_id: str) -> ApprovalGrantConsumption | None: ...


__all__ = [
    "ApprovalConsumptionConflict",
    "ApprovalConsumptionStoreError",
    "ApprovalGrantConsumption",
    "ApprovalGrantConsumptionStatus",
    "ApprovalGrantConsumptionStorePort",
]
