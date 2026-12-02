"""Content-light gateway decision audit adapters."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional

from krelcode.contracts.event_log import EventLogPort
from krelcode.contracts.gateway import (
    GatewayAuditPort,
    GatewayContext,
    GatewayCorrelation,
    GatewayDecision,
    GatewayLayer,
)


class GatewayAuditUnavailable(RuntimeError):
    """A strict gateway could not persist an admission decision."""


@dataclass(frozen=True)
class GatewayAuditRecord:
    layer: GatewayLayer
    action: str
    request_id: str
    tenant_id: str
    principal_id: str
    allowed: bool
    reason: str
    route: str
    correlation: GatewayCorrelation
    metadata: Mapping[str, object]
    principal_digest: str = ""
    principal_source: str = ""
    delegation_id: str = ""
    delegation_digest: str = ""
    approval_case_id: str = ""
    policy_version: str = ""
    budget_reservation_id: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "type": "gateway_decision",
            "layer": self.layer.value,
            "action": self.action,
            "request_id": self.request_id,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "principal_digest": self.principal_digest,
            "principal_source": self.principal_source,
            "allowed": self.allowed,
            "reason": self.reason,
            "route": self.route,
            "correlation": self.correlation.to_dict(),
            "delegation_id": self.delegation_id,
            "delegation_digest": self.delegation_digest,
            "approval_case_id": self.approval_case_id,
            "policy_version": self.policy_version,
            "budget_reservation_id": self.budget_reservation_id,
            "metadata": dict(self.metadata),
        }


class NullGatewayAudit(GatewayAuditPort):
    @property
    def available(self) -> bool:
        return False

    def record(
        self,
        layer: GatewayLayer,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
        *,
        correlation: GatewayCorrelation | None = None,
    ) -> None:
        return None


class InMemoryGatewayAudit(GatewayAuditPort):
    """Bounded in-memory audit adapter for tests and local diagnostics."""

    def __init__(self, limit: int = 10_000) -> None:
        self.limit = max(1, int(limit))
        self.records: list[GatewayAuditRecord] = []

    @property
    def available(self) -> bool:
        return True

    def record(
        self,
        layer: GatewayLayer,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
        *,
        correlation: GatewayCorrelation | None = None,
    ) -> None:
        self.records.append(GatewayAuditRecord(
            layer=GatewayLayer(layer),
            action=str(action or ""),
            request_id=context.request_id,
            tenant_id=context.tenant_id,
            principal_id=context.principal_id,
            allowed=decision.allowed,
            reason=decision.reason,
            route=decision.route,
            correlation=correlation or context.correlation(),
            metadata=dict(metadata),
            **_audit_context(context, metadata),
        ))
        if len(self.records) > self.limit:
            del self.records[:len(self.records) - self.limit]


class EventLogGatewayAudit(GatewayAuditPort):
    """Persist gateway decisions in the authoritative append-only event log."""

    def __init__(
        self,
        event_log: EventLogPort,
        *,
        fallback: Optional[GatewayAuditPort] = None,
        fail_closed: bool = False,
    ) -> None:
        self.event_log = event_log
        self.fallback = fallback
        self.fail_closed = bool(fail_closed)

    @property
    def available(self) -> bool:
        return True

    def record(
        self,
        layer: GatewayLayer,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
        *,
        correlation: GatewayCorrelation | None = None,
    ) -> None:
        record = GatewayAuditRecord(
            layer=GatewayLayer(layer),
            action=str(action or ""),
            request_id=context.request_id,
            tenant_id=context.tenant_id,
            principal_id=context.principal_id,
            allowed=decision.allowed,
            reason=decision.reason,
            route=decision.route,
            correlation=correlation or context.correlation(),
            metadata=dict(metadata),
            **_audit_context(context, metadata),
        )
        try:
            self.event_log.append(
                record.as_dict(),
                event_type="gateway_decision",
                session_id=context.session_id,
                turn_id=context.turn_id,
            )
        except (OSError, TypeError, ValueError):
            if self.fallback is not None:
                self.fallback.record(
                    layer,
                    context,
                    action,
                    decision,
                    metadata,
                    correlation=correlation,
                )
            elif self.fail_closed:
                raise GatewayAuditUnavailable(
                    "gateway audit event log append failed")


class CompositeGatewayAudit(GatewayAuditPort):
    def __init__(self, *sinks: GatewayAuditPort) -> None:
        self.sinks = tuple(sinks)

    @property
    def available(self) -> bool:
        return bool(self.sinks) and any(
            bool(getattr(sink, "available", True))
            for sink in self.sinks
        )

    def record(
        self,
        layer: GatewayLayer,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
        *,
        correlation: GatewayCorrelation | None = None,
    ) -> None:
        for sink in self.sinks:
            sink.record(
                layer,
                context,
                action,
                decision,
                metadata,
                correlation=correlation,
            )


class ComplianceAuditGatewayAdapter(GatewayAuditPort):
    """Map content-free gateway decisions into the managed audit chain."""

    def __init__(self, auditor: object) -> None:
        self.auditor = auditor

    @property
    def available(self) -> bool:
        return bool(getattr(self.auditor, "enabled", False))

    def record(
        self,
        layer: GatewayLayer,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
        *,
        correlation: GatewayCorrelation | None = None,
    ) -> None:
        record = GatewayAuditRecord(
            layer=GatewayLayer(layer),
            action=str(action or ""),
            request_id=context.request_id,
            tenant_id=context.tenant_id,
            principal_id=context.principal_id,
            allowed=decision.allowed,
            reason=decision.reason,
            route=decision.route,
            correlation=correlation or context.correlation(),
            metadata=dict(metadata),
            **_audit_context(context, metadata),
        )
        recorder = getattr(self.auditor, "record", None)
        if not callable(recorder):
            raise GatewayAuditUnavailable(
                "managed auditor does not expose record()")
        recorder("gateway_decision", record.as_dict())


class StrictGatewayAudit(GatewayAuditPort):
    def __init__(self, sink: GatewayAuditPort) -> None:
        self.sink = sink
        if hasattr(sink, "fail_closed"):
            setattr(sink, "fail_closed", True)

    @property
    def available(self) -> bool:
        return bool(getattr(self.sink, "available", True))

    def record(
        self,
        layer: GatewayLayer,
        context: GatewayContext,
        action: str,
        decision: GatewayDecision,
        metadata: Mapping[str, object],
        *,
        correlation: GatewayCorrelation | None = None,
    ) -> None:
        try:
            self.sink.record(
                layer,
                context,
                action,
                decision,
                metadata,
                correlation=correlation,
            )
        except Exception as exc:
            raise GatewayAuditUnavailable(
                f"gateway audit unavailable: {type(exc).__name__}") from exc


def _audit_context(
    context: GatewayContext,
    metadata: Mapping[str, object],
) -> dict[str, str]:
    principal = context.verified_principal
    return {
        "principal_digest": (
            principal.identity_digest
            if principal is not None
            else str(context.metadata.get("principal_identity_digest") or "")
        ),
        "principal_source": (
            str(getattr(principal.source, "value", principal.source))
            if principal is not None
            else str(context.metadata.get("principal_source") or "")
        ),
        "delegation_id": str(
            metadata.get("delegation_id")
            or context.metadata.get("delegation_id") or ""),
        "delegation_digest": str(
            metadata.get("delegation_digest")
            or context.metadata.get("delegation_digest") or ""),
        "approval_case_id": str(
            metadata.get("approval_case_id") or ""),
        "policy_version": str(metadata.get("policy_version") or ""),
        "budget_reservation_id": str(
            metadata.get("reservation_id")
            or metadata.get("request_reservation_id") or ""),
    }


__all__ = [
    "CompositeGatewayAudit",
    "EventLogGatewayAudit",
    "GatewayAuditUnavailable",
    "GatewayAuditRecord",
    "InMemoryGatewayAudit",
    "NullGatewayAudit",
    "StrictGatewayAudit",
]
