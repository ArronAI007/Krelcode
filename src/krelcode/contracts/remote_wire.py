"""Remote task wire contract: status, admission and control."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping
from .communication import TransportBackpressure

def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


class RemoteTaskStatus(str, Enum):
    SUBMITTED = "submitted"
    QUEUED = "queued"
    RUNNING = "running"
    INPUT_REQUIRED = "input_required"
    WAITING = "waiting"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    LOST = "lost"
    UNKNOWN = "unknown"

    @property
    def terminal(self) -> bool:
        return self in {
            RemoteTaskStatus.COMPLETED,
            RemoteTaskStatus.FAILED,
            RemoteTaskStatus.CANCELLED,
            RemoteTaskStatus.REJECTED,
            RemoteTaskStatus.LOST,
        }


class RemoteTaskEventKind(str, Enum):
    STATUS = "status"
    PROGRESS = "progress"
    MESSAGE = "message"
    ARTIFACT = "artifact"
    ERROR = "error"


@dataclass(frozen=True)
class RemoteTaskAdmission:
    """Structured result of a remote submission attempt."""

    accepted: bool
    reason_code: str = ""
    message: str = ""
    retryable: bool = False
    backpressure: TransportBackpressure = field(
        default_factory=TransportBackpressure)
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "accepted", bool(self.accepted))
        for name in ("reason_code", "message"):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        object.__setattr__(self, "retryable", bool(self.retryable))
        backpressure = self.backpressure
        if isinstance(backpressure, Mapping):
            backpressure = TransportBackpressure.from_dict(backpressure)
        if not isinstance(backpressure, TransportBackpressure):
            raise TypeError(
                "RemoteTaskAdmission.backpressure 类型无效")
        object.__setattr__(self, "backpressure", backpressure)
        object.__setattr__(self, "metadata", MappingProxyType(
            dict(self.metadata)))

    def to_dict(self) -> dict[str, object]:
        return {
            "accepted": self.accepted,
            "reason_code": self.reason_code,
            "message": self.message,
            "retryable": self.retryable,
            "backpressure": self.backpressure.to_dict(),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "RemoteTaskAdmission":
        return cls(
            accepted=bool(raw.get("accepted", False)),
            reason_code=str(raw.get("reason_code") or ""),
            message=str(raw.get("message") or ""),
            retryable=bool(raw.get("retryable", False)),
            backpressure=TransportBackpressure.from_dict(
                _mapping(raw.get("backpressure"))),
            metadata=_mapping(raw.get("metadata")),
        )


class RemoteTaskBackpressureError(RuntimeError):
    """A transport rejected submission before creating a remote task."""

    def __init__(self, admission: RemoteTaskAdmission) -> None:
        if admission.accepted:
            raise ValueError(
                "RemoteTaskBackpressureError 只接受 rejected admission")
        super().__init__(
            admission.message
            or admission.reason_code
            or "remote task admission rejected")
        self.admission = admission


class RemoteTaskControl(str, Enum):
    CANCEL = "cancel"
    PAUSE = "pause"
    RESUME = "resume"
    RETRY = "retry"
