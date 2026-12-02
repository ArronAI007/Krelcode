"""Strict egress enforcement evidence and DNS/IP rechecks."""

from __future__ import annotations

import pytest

from krelcode.contracts.egress import (
    EgressEnforcementEvidence,
    EgressEnforcementStatus,
)
from krelcode.safety.egress import (
    EgressEnforcementError,
    LocalEgressProxyBroker,
    egress_enforcement_from_mapping,
)


def _evidence() -> EgressEnforcementEvidence:
    return EgressEnforcementEvidence(
        direct_network_blocked=True,
        proxy_only_route=True,
        dns_policy_enforced=True,
        redirect_rechecks=True,
        audit_sink_available=True,
        source="sandbox-attestation",
        evidence_digest="egress-evidence-digest",
    )


def test_strict_egress_requires_complete_enforcement_evidence() -> None:
    broker = LocalEgressProxyBroker(
        "http://egress.internal:8080",
        strict=True,
    )
    with pytest.raises(EgressEnforcementError, match="direct-network"):
        broker.issue(
            task_id="task-1",
            tenant_id="tenant-1",
            allowed_domains=("api.example.com",),
        )

    incomplete = egress_enforcement_from_mapping({
        "direct_network_blocked": True,
        "proxy_only_route": False,
    })
    assert incomplete is not None
    with pytest.raises(EgressEnforcementError, match="incomplete"):
        broker.record_enforcement_evidence(incomplete)


def test_strict_egress_rechecks_resolved_ip_and_records_audit() -> None:
    broker = LocalEgressProxyBroker(
        "http://egress.internal:8080",
        strict=True,
        enforcement_evidence=_evidence(),
        resolver=lambda _domain: ("8.8.8.8",),
    )
    grant = broker.issue(
        task_id="task-1",
        tenant_id="tenant-1",
        environment_id="env-1",
        allowed_domains=("api.example.com",),
    )
    decision = broker.authorize_url(
        grant.grant_id,
        "https://api.example.com/v1",
        redirect_from="https://api.example.com/start",
    )
    assert decision.allowed is True
    assert decision.enforcement_status is EgressEnforcementStatus.ENFORCED
    assert decision.resolved_ips == ("8.8.8.8",)
    audit = broker.audit_records()[-1]
    assert audit.audit_id == decision.audit_id
    assert audit.redirect_from == "https://api.example.com/start"
    assert audit.allowed is True

    private_broker = LocalEgressProxyBroker(
        "http://egress.internal:8080",
        strict=True,
        enforcement_evidence=_evidence(),
        resolver=lambda _domain: ("169.254.169.254",),
    )
    private_grant = private_broker.issue(
        task_id="task-2",
        tenant_id="tenant-1",
        allowed_domains=("metadata.example.com",),
    )
    denied = private_broker.authorize_url(
        private_grant.grant_id,
        "https://metadata.example.com/latest/meta-data",
    )
    assert denied.allowed is False
    assert "private" in denied.reason
    assert private_broker.audit_records()[-1].resolved_ips == (
        "169.254.169.254",
    )


def test_non_strict_broker_exposes_advisory_status() -> None:
    broker = LocalEgressProxyBroker("http://egress.internal:8080")
    grant = broker.issue(
        task_id="task-1",
        tenant_id="tenant-1",
        allowed_domains=("api.example.com",),
    )
    decision = broker.authorize_url(
        grant.grant_id, "https://api.example.com")
    assert decision.allowed is True
    assert decision.enforcement_status is EgressEnforcementStatus.ADVISORY
