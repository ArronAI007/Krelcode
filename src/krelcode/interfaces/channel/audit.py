"""Channel audit adapters with content-light records."""

from __future__ import annotations

from typing import Mapping, Protocol

from krelcode.contracts.channel import ChannelAuditPort


class _AuditSinkPort(Protocol):
    def record(
        self,
        event_type: str,
        data: Mapping[str, object] | None = None,
        *,
        timestamp: float | None = None,
    ) -> object: ...


class ChannelAuditAdapter(ChannelAuditPort):
    def __init__(self, sink: _AuditSinkPort) -> None:
        self.sink = sink

    def record(
        self,
        event_type: str,
        data: Mapping[str, object],
    ) -> None:
        self.sink.record(event_type, dict(data))


class MemoryChannelAudit(ChannelAuditPort):
    """Bounded in-memory audit adapter for diagnostics and tests."""

    def __init__(self, max_records: int = 1_000) -> None:
        self.max_records = max(1, int(max_records))
        self.records: list[tuple[str, dict[str, object]]] = []

    def record(
        self,
        event_type: str,
        data: Mapping[str, object],
    ) -> None:
        self.records.append((str(event_type), dict(data)))
        if len(self.records) > self.max_records:
            del self.records[:len(self.records) - self.max_records]


__all__ = ["ChannelAuditAdapter", "MemoryChannelAudit"]
