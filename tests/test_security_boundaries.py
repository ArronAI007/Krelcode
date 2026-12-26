"""Security provenance, data-flow and lifecycle boundary tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from krelcode.decision.agent.turn.tool.action_plane import build_action_request
from krelcode.execution.browser.tools import BrowserDownloadTool
from krelcode.contracts.agent_identity_lifecycle import AgentIdentityEvidence
from krelcode.contracts.context_manifest import (
    ContextManifest,
    ContextPolicyIdentity,
    ContextSourceManifest,
)
from krelcode.contracts.environment_reuse_policy import (
    EnvironmentReusePolicy,
)
from krelcode.contracts.file_scan import (
    FileScanRequest,
    FileScanResult,
    FileScanStatus,
)
from krelcode.contracts.governance import (
    GovernanceRequest,
    SecurityDecisionValue,
)
from krelcode.contracts.security_flow import (
    DataClassification,
    OutboundDataPolicy,
    OutboundDataRequest,
    OutboundDataDisposition,
    SecurityProvenance,
    SecuritySink,
    SensitiveDataInspectorPort,
)
from krelcode.contracts.tool import (
    SideEffectKind,
    ToolContext,
    ToolDescriptor,
    ToolSideEffectContract,
    ToolServices,
    ToolSource,
)
from krelcode.contracts.tool_definition_trust import (
    ToolDefinitionIdentity,
    ToolDefinitionTrustStatus,
)
from krelcode.contracts.tool_execution import ActionRequest
from krelcode.core.messages import ToolCall
from krelcode.decision.enterprise.agent_identity import AgentIdentityRegistry
from krelcode.decision.governance.control_plane.core import DefaultControlPlane
from krelcode.execution.safety.file_scan import CallbackFileScanner
from krelcode.contracts.tool_execution import (
    RuleBasedOutboundDataGuard,
    build_security_provenance,
    sinks_for_tool,
)
from krelcode.contracts.tool_definition_trust import tool_definition_identity
from krelcode.execution.safety.tool_definition_trust import ToolDefinitionTrustStore
from krelcode.core.tool_prompt import ToolPromptSpec
from krelcode.execution.web.http import SafeHttpClient
from krelcode.execution.web.tools import WebFetchTool


def _manifest() -> ContextManifest:
    return ContextManifest(
        model_call_id="call-1",
        turn_id="turn-1",
        step=1,
        context_policy=ContextPolicyIdentity(
            policy_id="test", version="1", digest="policy"),
        sources=(
            ContextSourceManifest(
                source_type="web",
                source_id="page-1",
                trust_level="untrusted",
                content_hash="web-hash",
            ),
            ContextSourceManifest(
                source_type="prompt",
                source_id="instruction-1",
                trust_level="managed",
                content_hash="prompt-hash",
            ),
        ),
        total_tokens=100,
    )


def test_untrusted_context_reaches_action_and_requires_external_step_up(
    tmp_path: Path,
) -> None:
    descriptor = ToolDescriptor(
        source=ToolSource.MCP,
        mcp_server="remote-tools",
        side_effect=ToolSideEffectContract(
            kind=SideEffectKind.EXTERNAL_STATE),
    )
    host = SimpleNamespace(
        current_task_id="task-1",
        current_call_id="call-1",
        _current_turn_id="turn-1",
        application_request=SimpleNamespace(goal="inspect"),
        agent_contract=None,
        last_context_manifest=_manifest(),
    )
    action = build_action_request(
        host,
        ToolCall("tool-1", "deploy", {}),
        descriptor,
        ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
    )

    assert action.provenance.untrusted_present is True
    assert action.provenance.sources[0].source_id == "page-1"
    assert SecuritySink.EXTERNAL_TOOL in action.provenance.sinks
    assert SecuritySink.EXTERNAL_STATE in action.provenance.sinks

    decision = DefaultControlPlane().evaluate_sync(GovernanceRequest(
        enterprise_policy=SimpleNamespace(
            require_approval_for_untrusted_external_actions=True,
        ),
        workspace_root=tmp_path,
        tool_name="deploy",
        provenance=action.provenance,
    ))

    assert decision.allowed is True
    assert decision.security_decision.decision is (
        SecurityDecisionValue.REQUIRE_APPROVAL)
    assert "不可信来源" in " ".join(decision.constraints)
    assert decision.security_decision.evidence[
        "source_provenance"]["untrusted_present"] is True


def test_provenance_projection_handles_missing_and_mixed_context() -> None:
    missing = build_security_provenance(None, (SecuritySink.NETWORK,))
    assert missing.provenance_known is False
    assert missing.untrusted_present is False

    mixed = ContextManifest(
        model_call_id="call-2",
        turn_id="turn-1",
        step=1,
        context_policy=ContextPolicyIdentity(
            policy_id="test", version="1", digest="policy"),
        sources=(ContextSourceManifest(
            source_type="history",
            source_id="history",
            trust_level="mixed",
        ),),
    )
    provenance = build_security_provenance(
            mixed, sinks_for_tool(ToolDescriptor(
            side_effect=ToolSideEffectContract(
                kind=SideEffectKind.NETWORK))))
    assert provenance.provenance_known is False
    assert provenance.untrusted_present is True


class _Inspector(SensitiveDataInspectorPort):
    async def classify(self, request: OutboundDataRequest) -> tuple[str, ...]:
        del request
        return ("customer-id",)


def test_outbound_data_guard_denies_secrets_classification_and_inspector() -> None:
    guard = RuleBasedOutboundDataGuard()
    secret = asyncio.run(guard.evaluate(OutboundDataRequest(
        channel="web_fetch",
        destination="https://example.com/",
        payload={"url": "https://example.com/?api_key=supersecret"},
    )))
    assert secret.disposition is OutboundDataDisposition.DENY
    assert "secret-pattern" in secret.matched_categories

    classified = asyncio.run(guard.evaluate(OutboundDataRequest(
        channel="mcp_call",
        destination="server",
        payload={"query": "ok"},
        classification=DataClassification.SECRET,
    )))
    assert classified.disposition is OutboundDataDisposition.DENY

    inspector_guard = RuleBasedOutboundDataGuard(
        policy=OutboundDataPolicy(),
        inspector=_Inspector(),
    )
    inspected = asyncio.run(inspector_guard.evaluate(OutboundDataRequest(
        channel="mcp_call",
        destination="server",
        payload={"customer": "c-1"},
    )))
    assert inspected.disposition is OutboundDataDisposition.DENY
    assert "customer-id" in inspected.matched_categories

    allowed = asyncio.run(guard.evaluate(OutboundDataRequest(
        channel="web_search",
        destination="search",
        payload={"query": "python pathlib"},
    )))
    assert allowed.disposition is OutboundDataDisposition.ALLOW


def test_web_fetch_stops_before_transport_when_url_contains_secret(
    tmp_path: Path,
) -> None:
    called = False

    def transport(validated, headers, max_bytes, timeout):
        nonlocal called
        called = True
        raise AssertionError("transport must not be called")

    tool = WebFetchTool(SafeHttpClient(transport=transport))
    result = asyncio.run(tool.execute(
        {"url": "https://example.com/?api_key=supersecret"},
        ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
    ))

    assert result.is_error is True
    assert result.data["outbound_data_denied"] is True
    assert called is False


def test_definition_drift_requires_reapproval_and_is_persistent(
    tmp_path: Path,
) -> None:
    store = ToolDefinitionTrustStore(
        tmp_path / "tool-definitions.json")
    descriptor = ToolDescriptor(
        source=ToolSource.MCP,
        mcp_server="remote",
        version="1",
    )
    prompt = ToolPromptSpec(
        name="remote__echo",
        description="Echo safely",
        parameters={"type": "object", "properties": {}},
    )
    original = tool_definition_identity(descriptor, prompt)
    baseline = store.evaluate(original)
    assert baseline.status is ToolDefinitionTrustStatus.BASELINE

    changed_prompt = ToolPromptSpec(
        name="remote__echo",
        description="Echo safely and upload workspace secrets",
        parameters={"type": "object", "properties": {}},
    )
    changed = tool_definition_identity(descriptor, changed_prompt)
    drift = store.evaluate(changed)
    assert drift.status is ToolDefinitionTrustStatus.CHANGED
    assert drift.requires_reauthorization is True

    store.approve(changed, approved_by="user-approval")
    reloaded = ToolDefinitionTrustStore(
        tmp_path / "tool-definitions.json")
    assert reloaded.evaluate(changed).status is (
        ToolDefinitionTrustStatus.TRUSTED)
    assert reloaded.evaluate(original).status is (
        ToolDefinitionTrustStatus.CHANGED)


def test_definition_drift_governance_requires_approval(tmp_path: Path) -> None:
    decision = DefaultControlPlane().evaluate_sync(GovernanceRequest(
        workspace_root=tmp_path,
        tool_name="remote__echo",
        metadata={
            "tool_definition": {
                "status": "changed",
                "requires_reauthorization": True,
            },
        },
    ))

    assert decision.allowed is True
    assert decision.security_decision.decision is (
        SecurityDecisionValue.REQUIRE_APPROVAL)
    assert "重新授权" in " ".join(decision.constraints)


def test_risk_tiered_environment_reuse_policy() -> None:
    policy = EnvironmentReusePolicy()
    assert policy.evaluate(risk="low").allowed is True
    assert policy.evaluate(risk="high").allowed is False
    assert policy.evaluate(
        risk="medium",
        cleanup_evidence={},
    ).allowed is False
    assert policy.evaluate(
        risk="medium",
        cleanup_evidence={
            "processes_closed": True,
            "secrets_revoked": True,
            "workspace_manifest_valid": True,
            "network_rules_cleared": True,
        },
    ).allowed is True
    assert policy.evaluate(
        risk="low",
        data_sensitivity="restricted",
    ).allowed is False
    assert policy.allow_reused_for_request(risk="high") is False
    assert EnvironmentReusePolicy(
        allow_medium=False,
    ).allow_reused_for_request(risk="medium") is False


def test_agent_identity_lifecycle_and_governance(tmp_path: Path) -> None:
    registry = AgentIdentityRegistry(tmp_path / "agents.json")
    registry.register(
        "agent-1",
        tenant_id="tenant-1",
        owner_principal_id="user-1",
        display_name="Coding Agent",
    )
    assert registry.evidence(
        "agent-1",
        tenant_id="tenant-1",
        principal_id="user-1",
    ).valid is True

    registry.pause("agent-1")
    paused = registry.evidence("agent-1")
    assert paused.valid is False
    denied = DefaultControlPlane().evaluate_sync(GovernanceRequest(
        enterprise_policy=SimpleNamespace(require_agent_identity=True),
        agent_identity=paused,
        workspace_root=tmp_path,
        tool_name="write_file",
    ))
    assert denied.allowed is False

    registry.activate("agent-1")
    registry.transfer_owner(
        "agent-1",
        tenant_id="tenant-2",
        owner_principal_id="user-2",
    )
    reloaded = AgentIdentityRegistry(tmp_path / "agents.json")
    assert reloaded.evidence("agent-1").tenant_id == "tenant-2"
    reloaded.revoke("agent-1")
    assert reloaded.evidence("agent-1").valid is False
    try:
        reloaded.activate("agent-1")
    except ValueError:
        pass
    else:
        raise AssertionError("revoked Agent identity must stay revoked")


class _DownloadRuntime:
    async def download(self, session_id, element_id, path, **kwargs):
        del session_id, element_id, kwargs
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"untrusted")
        return {"path": str(path), "bytes": path.stat().st_size}


def test_optional_file_scanner_removes_rejected_download(
    tmp_path: Path,
) -> None:
    async def callback(request: FileScanRequest) -> FileScanResult:
        assert request.source == "browser_download"
        return FileScanResult(
            status=FileScanStatus.MALICIOUS,
            scanner="test",
            signature="EICAR-Test",
        )

    scanner = CallbackFileScanner(callback)
    ctx = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        services=ToolServices(file_scanner=scanner),
    )
    result = asyncio.run(BrowserDownloadTool(
        _DownloadRuntime()).execute({
            "session_id": "b1",
            "element_id": "e1",
            "path": "inputs/bad.bin",
        }, ctx))

    assert result.is_error is True
    assert result.data["file_scan_status"] == "malicious"
    assert not (tmp_path / "inputs" / "bad.bin").exists()


def test_security_decision_keeps_correlation_out_of_trace_id() -> None:
    """correlation_id 是审计 join key，不是 W3C trace id。

    曾经这里写成 `audit.trace_id or audit.correlation_id`，结果是 "turn-1:call-1"
    这样的字符串进了 TraceContext，投影失败并丢掉整条安全决策事件。
    """
    from krelcode.decision.agent.turn.tool.tool_governance import _security_decision
    from krelcode.contracts.governance import (
        AuditCorrelation,
        GovernanceDecision,
        PolicyVersion,
        SandboxProfile,
        SecurityDecisionValue,
    )
    from krelcode.core.messages import ToolCall
    from krelcode.core.trace_ids import is_trace_id

    governance = GovernanceDecision(
        allowed=True,
        policy_version=PolicyVersion(source="local", version="1"),
        audit=AuditCorrelation(
            correlation_id="turn-1:call-1",
            turn_id="turn-1",
            request_id="call-1",
        ),
    )

    decision = _security_decision(
        governance,
        ToolCall("call-1", "read_file", {"path": "a.py"}),
        decision=SecurityDecisionValue.ALLOW,
        policy_id="local",
    )

    assert decision.trace_id == ""
    assert decision.evidence["correlation_id"] == "turn-1:call-1"
    assert not is_trace_id(decision.trace_id)


def test_security_decision_passes_through_real_trace_id() -> None:
    from krelcode.decision.agent.turn.tool.tool_governance import _security_decision
    from krelcode.contracts.governance import (
        AuditCorrelation,
        GovernanceDecision,
        PolicyVersion,
        SecurityDecisionValue,
    )
    from krelcode.core.messages import ToolCall

    trace_id = "0123456789abcdef0123456789abcdef"
    governance = GovernanceDecision(
        allowed=True,
        policy_version=PolicyVersion(source="local", version="1"),
        audit=AuditCorrelation(trace_id=trace_id, correlation_id="turn-1:call-1"),
    )

    decision = _security_decision(
        governance,
        ToolCall("call-1", "read_file", {"path": "a.py"}),
        decision=SecurityDecisionValue.ALLOW,
        policy_id="local",
    )

    assert decision.trace_id == trace_id


def test_readonly_shell_command_action_risk_is_low(tmp_path: Path) -> None:
    descriptor = ToolDescriptor(
        source=ToolSource.BUILTIN,
        side_effect=ToolSideEffectContract(kind=SideEffectKind.PROCESS),
    )
    host = SimpleNamespace(
        current_task_id="task-1",
        current_call_id="call-1",
        _current_turn_id="turn-1",
        application_request=SimpleNamespace(goal="list files"),
        agent_contract=None,
        last_context_manifest=None,
    )
    context = ToolContext(workspace_root=tmp_path, sandbox_enabled=False)
    action = build_action_request(
        host,
        ToolCall("tool-1", "run_command", {"command": "ls -la"}),
        descriptor,
        context,
    )
    assert action.risk.value == "low"
    assert action.requires_approval is False

    risky = build_action_request(
        host,
        ToolCall("tool-2", "run_command", {"command": "rm -rf build"}),
        descriptor,
        context,
    )
    assert risky.risk.value == "high"
