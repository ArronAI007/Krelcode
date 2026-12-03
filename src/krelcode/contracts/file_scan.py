"""Optional imported-file malware scanning contracts."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol


def _text(value: object) -> str:
    return str(value or "").strip()


class FileScanStatus(str, Enum):
    CLEAN = "clean"
    MALICIOUS = "malicious"
    ERROR = "error"
    NOT_CONFIGURED = "not_configured"


@dataclass(frozen=True)
class FileScanRequest:
    path: str
    size_bytes: int = 0
    media_type: str = ""
    source: str = ""
    task_id: str = ""
    tool_call_id: str = ""
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "path", "media_type", "source", "task_id", "tool_call_id",
        ):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        if not self.path:
            raise ValueError("FileScanRequest.path 不能为空")
        object.__setattr__(
            self, "size_bytes", max(0, int(self.size_bytes)))
        object.__setattr__(
            self, "metadata", MappingProxyType(dict(self.metadata)))


@dataclass(frozen=True)
class FileScanResult:
    status: FileScanStatus | str
    scanner: str = ""
    signature: str = ""
    reason: str = ""
    fail_closed: bool = True
    duration_ms: float = 0.0
    scanned_at: float = field(default_factory=time.time)
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", FileScanStatus(self.status))
        for name in ("scanner", "signature", "reason"):
            object.__setattr__(
                self, name, _text(getattr(self, name)))
        object.__setattr__(self, "fail_closed", bool(self.fail_closed))
        object.__setattr__(
            self, "duration_ms", max(0.0, float(self.duration_ms)))
        object.__setattr__(
            self, "scanned_at", max(0.0, float(self.scanned_at)))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    @property
    def allowed(self) -> bool:
        status = FileScanStatus(self.status)
        if status in {FileScanStatus.CLEAN, FileScanStatus.NOT_CONFIGURED}:
            return True
        return not self.fail_closed

    def to_dict(self) -> dict[str, object]:
        return {
            "status": FileScanStatus(self.status).value,
            "scanner": self.scanner,
            "signature": self.signature,
            "reason": self.reason,
            "fail_closed": self.fail_closed,
            "duration_ms": self.duration_ms,
            "scanned_at": self.scanned_at,
            "evidence": dict(self.evidence),
        }


class FileScannerPort(Protocol):
    async def scan(self, request: FileScanRequest) -> FileScanResult: ...


async def scan_not_configured(
    request: FileScanRequest,
) -> FileScanResult:
    del request
    return FileScanResult(
        status=FileScanStatus.NOT_CONFIGURED,
        scanner="none",
        reason="no optional file scanner configured",
    )


__all__ = [
    "FileScanRequest",
    "FileScanResult",
    "FileScanStatus",
    "FileScannerPort",
    "scan_not_configured",
]
