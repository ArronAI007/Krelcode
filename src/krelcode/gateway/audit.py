"""Content-light gateway decision audit adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from krelcode.contracts.event_log import EventLogPort
from krelcode.contracts.gateway_decision import GatewayDecision, GatewayLayer
from krelcode.contracts.gateway_request import GatewayContext, GatewayCorrelation
from krelcode.contracts.gateway_ports import GatewayAuditPort
from krelcode.contracts.policy_evaluation import (
    PolicyEvaluationStage,
    PolicyEvaluationStep,
    PolicyEvaluationTrace,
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
    authority_digest: str = ""
    authority_boundary_id: str = ""
    budget_reservation_id: str = ""
    evaluation_trace: Mapping[str, object] = field(default_factory=dict)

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
            "authority_digest": self.authority_digest,
            "authority_boundary_id": self.authority_boundary_id,
            "budget_reservation_id": self.budget_reservation_id,
            "evaluation_trace": dict(self.evaluation_trace),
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
            **_audit_context(layer, action, context, decision, metadata),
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
            **_audit_context(layer, action, context, decision, metadata),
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
            **_audit_context(layer, action, context, decision, metadata),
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
    layer: GatewayLayer,
    action: str,
    context: GatewayContext,
    decision: GatewayDecision,
    metadata: Mapping[str, object],
) -> dict[str, Any]:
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
        "authority_digest": str(
            context.metadata.get("team_authority_digest")
            or context.metadata.get("authority_digest")
            or metadata.get("team_authority_digest")
            or metadata.get("authority_digest") or ""),
        "authority_boundary_id": str(
            context.metadata.get("team_authority_boundary_id")
            or metadata.get("team_authority_boundary_id") or ""),
        "budget_reservation_id": str(
            metadata.get("reservation_id")
            or metadata.get("request_reservation_id") or ""),
        "evaluation_trace": _policy_trace(
            layer,
            context,
            action=action,
            decision=decision,
            metadata=metadata,
        ).to_dict(),
    }


def _policy_trace(
    layer: GatewayLayer,
    context: GatewayContext,
    *,
    action: str,
    decision: GatewayDecision,
    metadata: Mapping[str, object],
) -> PolicyEvaluationTrace:
    principal = context.verified_principal
    subject_digest = (
        principal.identity_digest if principal is not None
        else str(context.metadata.get("principal_identity_digest") or "")
    )
    policy_version = str(
        metadata.get("policy_version")
        or context.metadata.get("policy_version") or "")
    policy_digest = str(
        metadata.get("policy_digest")
        or context.metadata.get("policy_digest") or "")
    rules = (
        metadata.get("matched_rule_ids")
        or decision.metadata.get("matched_rule_ids")
        or context.metadata.get("matched_rule_ids")
    )
    matched_rules = (
        tuple(str(item) for item in rules)
        if isinstance(rules, (list, tuple, set, frozenset))
        else ()
    )
    resource = str(
        metadata.get("resource")
        or context.metadata.get("resource")
        or decision.route or f"{layer.value}:{action}")
    common = PolicyEvaluationStep(
        stage=PolicyEvaluationStage.AUTHENTICATION,
        decision=(
            "not_evaluated" if "dependency_deny" in action
            else "allow" if principal is not None and principal.authenticated
            else "allow_local" if principal is not None
            else "deny"
        ),
        reason=decision.reason if "auth" in action else "",
        policy_id="verified-principal",
        policy_version=policy_version,
        policy_digest=policy_digest,
        matched_rule_ids=matched_rules,
        subject_digest=subject_digest,
        resource=resource,
        action=action,
    )
    steps: list[PolicyEvaluationStep] = [common]
    if "auth_deny" in action or "identity_deny" in action:
        return PolicyEvaluationTrace(
            trace_id=context.request_id,
            steps=tuple(steps),
            final_decision="deny",
        )
    if "dependency_deny" not in action:
        steps.append(PolicyEvaluationStep(
            stage=PolicyEvaluationStage.AUTHORITY,
            decision="allow" if decision.allowed else "deny",
            reason=decision.reason,
            policy_id=decision.route or f"{layer.value}-authority",
            policy_version=policy_version,
            policy_digest=policy_digest,
            matched_rule_ids=matched_rules,
            subject_digest=subject_digest,
            resource=resource,
            action=action,
        ))
    if any(token in action for token in (
        "admit", "submit", "complete", "error", "execution_settled",
    )):
        steps.append(PolicyEvaluationStep(
            stage=PolicyEvaluationStage.BUDGET,
            decision="allow" if decision.allowed else "deny",
            reason=decision.reason,
            policy_id="budget-admission",
            policy_version=policy_version,
            reservation_id=str(
                metadata.get("reservation_id")
                or metadata.get("request_reservation_id") or ""),
            subject_digest=subject_digest,
            resource=resource,
            action=action,
        ))
    approval_case_id = str(
        metadata.get("approval_case_id")
        or context.metadata.get("approval_case_id") or "")
    if approval_case_id:
        steps.append(PolicyEvaluationStep(
            stage=PolicyEvaluationStage.APPROVAL,
            decision=str(
                metadata.get("approval_status")
                or context.metadata.get("approval_status")
                or "approved"),
            policy_id="approval-case",
            policy_version=policy_version,
            approval_case_id=approval_case_id,
            subject_digest=subject_digest,
            resource=resource,
            action=action,
        ))
    if any(token in action for token in (
        "complete", "error", "execution_settled",
    )):
        steps.append(PolicyEvaluationStep(
            stage=PolicyEvaluationStage.EXECUTION,
            decision=str(
                metadata.get("execution_status")
                or ("succeeded" if action.endswith("complete") else "failed")
            ),
            reason=str(metadata.get("error_type") or ""),
            policy_id="gateway-execution",
            subject_digest=subject_digest,
            resource=resource,
            action=action,
            metadata={
                "result_digest": str(
                    metadata.get("result_digest") or ""),
                "side_effect_status": str(
                    metadata.get("side_effect_status") or ""),
                "idempotency_key": str(
                    metadata.get("idempotency_key") or ""),
            },
        ))
    return PolicyEvaluationTrace(
        trace_id=context.request_id,
        steps=tuple(steps),
        final_decision=str(
            metadata.get("execution_status")
            or ("succeeded" if action.endswith("complete") else "")
            or ("failed" if action.endswith("error") else "")
            or ("allow" if decision.allowed else "deny")
        ),
    )


__all__ = [
    "CompositeGatewayAudit",
    "EventLogGatewayAudit",
    "GatewayAuditUnavailable",
    "GatewayAuditRecord",
    "InMemoryGatewayAudit",
    "NullGatewayAudit",
    "StrictGatewayAudit",
]
