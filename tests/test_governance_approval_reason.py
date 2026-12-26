"""Governance approval decisions must expose the real triggering reason."""

from __future__ import annotations

from pathlib import Path

from krelcode.contracts.governance import (
    AuditCorrelation,
    GovernanceRequest,
    SandboxProfile,
    SecurityDecisionValue,
)
from krelcode.contracts.runtime_ports import RuntimeSnapshot
from krelcode.decision.governance.control_plane import DefaultControlPlane


def _request(**overrides):
    base = dict(
        runtime=RuntimeSnapshot(session_id="s"),
        action="tool.execute",
        resource="tool",
        tool_name="memory_search",
        tool_arguments={"query": "x"},
        workspace_root=Path("/tmp"),
        sandbox_profile=SandboxProfile(
            backend="static", enabled=True, network=False),
        audit=AuditCorrelation(
            correlation_id="c", session_id="s", turn_id="t", request_id="r"),
        tool_source="builtin",
        risk="low",
        data_sensitivity="internal",
        side_effect="none",
        reversibility="reversible",
    )
    base.update(overrides)
    return GovernanceRequest(**base)


def test_changed_tool_definition_approval_reason_is_specific():
    decision = DefaultControlPlane().evaluate_sync(_request(metadata={
        "tool_definition": {
            "status": "changed",
            "requires_reauthorization": True,
            "reason": "tool description, schema or implementation changed",
        },
    }))
    assert decision.security_decision.decision is (
        SecurityDecisionValue.REQUIRE_APPROVAL)
    assert "Tool definition 发生变化" in decision.security_decision.reason
    assert "schema or implementation changed" in decision.security_decision.reason


def test_risk_based_approval_reason_is_not_empty():
    decision = DefaultControlPlane().evaluate_sync(_request(risk="high"))
    assert decision.security_decision.decision is (
        SecurityDecisionValue.REQUIRE_APPROVAL)
    assert "风险等级要求人工审批" in decision.security_decision.reason


def test_denial_reason_wins_over_approval_constraints():
    blocked = DefaultControlPlane().evaluate_sync(_request(
        runtime=RuntimeSnapshot(
            session_id="s", tool_allowlist=frozenset({"other"})),
        risk="high",
    ))
    assert not blocked.allowed
    assert "allowlist 不允许" in blocked.security_decision.reason
    assert "风险等级" not in blocked.security_decision.reason
