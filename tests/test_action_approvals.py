"""Action-bound preview, approval grant, revalidation and verification."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.contracts.approvals import (
    ApprovalScope,
    VerificationStatus,
    arguments_digest,
)
from krelcode.contracts.acceptance import (
    AcceptanceContract,
    AcceptanceEvidence,
    AcceptanceResult,
    AcceptanceStatus,
    HumanReviewSignature,
)
from krelcode.contracts.governance import (
    GovernanceRequest,
    PolicyVersion,
    SandboxProfile,
)
from krelcode.contracts.tool import (
    SideEffectKind,
    ToolContext,
    ToolDescriptor,
    ToolExecutionRuntime,
    ToolSideEffectContract,
)
from krelcode.contracts.tool_execution import ActionRequest, ToolExecutionResult
from krelcode.core.events import ApprovalRequested, EventBus
from krelcode.core.messages import ToolCall
from krelcode.decision.governance.control_plane import DefaultControlPlane
from krelcode.execution.safety.approval_context import build_action_approval_request, grant_approval, validate_approval_grant, verify_action_effect
from krelcode.execution.safety.policy import ToolPermissionPolicy
from krelcode.interfaces.ui.approval import ApprovalBroker


def _descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        side_effect=ToolSideEffectContract(
            kind=SideEffectKind.FILE_MUTATION,
            replay_safe=False,
            idempotent=False,
            preflight_check="read current file",
            compensation="restore previous file version",
        ),
        data_sensitivity="internal",
    )


def test_policy_emits_action_bound_preview_and_grant(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("old\n", encoding="utf-8")
    bus = EventBus()
    events: list[object] = []
    bus.subscribe(events.append)
    policy = ToolPermissionPolicy(
        approver=lambda _call, _reason: "yes",
        bus=bus,
        workspace_root=tmp_path,
        review_writes=True,
    )
    context = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        tool_descriptor=_descriptor(),
    )

    decision = asyncio.run(policy.check(
        ToolCall("call-1", "write_file", {
            "path": "target.txt",
            "content": "new\n",
        }),
        context,
    ))

    assert decision.allowed
    assert decision.grant is not None
    assert decision.grant.scope is ApprovalScope.ONCE
    assert decision.grant.target_versions["target.txt"]
    approval_events = [
        item for item in events if isinstance(item, ApprovalRequested)
    ]
    assert approval_events
    assert approval_events[0].approval_request["preview"]["target_versions"]


def test_approval_rechecks_file_version_after_wait(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("old\n", encoding="utf-8")
    broker = ApprovalBroker()
    policy = ToolPermissionPolicy(
        approver=broker.request,
        workspace_root=tmp_path,
        review_writes=True,
    )
    context = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        tool_descriptor=_descriptor(),
    )

    async def scenario() -> None:
        task = asyncio.create_task(policy.check(
            ToolCall("call-2", "write_file", {
                "path": "target.txt",
                "content": "new\n",
            }),
            context,
        ))
        request = await broker.next_request()
        assert request is not None
        assert request.action_request is not None
        assert request.action_request.preview.target_versions
        target.write_text("changed by user\n", encoding="utf-8")
        broker.resolve("yes")
        decision = await task
        assert decision.allowed is False
        assert "目标对象版本" in decision.reason

    asyncio.run(scenario())


def test_stale_approval_grant_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("old\n", encoding="utf-8")
    call = ToolCall("call-3", "write_file", {
        "path": "target.txt",
        "content": "new\n",
    })
    context = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        tool_descriptor=_descriptor(),
    )
    request = build_action_approval_request(call, context, "write target")
    grant = grant_approval(request, approver_id="user-1")
    target.write_text("changed\n", encoding="utf-8")
    action = ActionRequest(
        action_id=request.action_id,
        capability_id="write_file",
        arguments=call.arguments,
        arguments_digest=arguments_digest(call.arguments),
        preview_id=request.preview.preview_id,
        preview_digest=request.preview.digest,
        target_versions=dict(grant.target_versions),
        resource_scope={"workspace_root": str(tmp_path)},
        approval_grant_id=grant.grant_id,
    )

    validation = validate_approval_grant(grant, action)

    assert validation.valid is False
    assert validation.reapproval_required is True


def test_file_effect_verification_records_postcondition(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("new\n", encoding="utf-8")
    action = ActionRequest(
        action_id="action-1",
        capability_id="write_file",
        arguments={"path": "target.txt"},
        side_effect=SideEffectKind.FILE_MUTATION,
        resource_scope={"workspace_root": str(tmp_path)},
    )

    verification = verify_action_effect(
        action,
        ToolExecutionResult(content="ok", runtime=ToolExecutionRuntime.LOCAL),
    )

    assert verification.status is VerificationStatus.VERIFIED
    assert verification.target_versions_after["target.txt"]


def test_high_risk_governance_request_requires_approval() -> None:
    decision = asyncio.run(DefaultControlPlane().evaluate(
        GovernanceRequest(
            action="tool.execute",
            resource="production-db",
            risk="critical",
            side_effect="external_state",
            reversibility="irreversible",
            policy_version=PolicyVersion(source="test"),
            sandbox_profile=SandboxProfile(),
        ),
    ))

    assert decision.allowed is True
    assert decision.security_decision.decision.value == "require_approval"


def test_human_review_signature_binds_evidence_and_response() -> None:
    result = AcceptanceResult(
        status=AcceptanceStatus.NEEDS_REVIEW,
        request_goal="ship",
        contract=AcceptanceContract(),
        evidence=(
            AcceptanceEvidence(
                kind="test-result",
                source="run_command",
                passed=True,
                digest="abc123",
            ),
        ),
        final_response_hash="response-hash",
    )

    signature = HumanReviewSignature.from_result(
        result,
        approver_id="reviewer@example.com",
    )

    assert signature.approver_id == "reviewer@example.com"
    assert signature.final_response_hash == "response-hash"
    assert signature.evidence_digest
    assert signature.scope == "task"


def test_run_command_approval_preview_risk_matches_request_risk(
    tmp_path,
) -> None:
    from krelcode.contracts.tool import ToolDescriptor
    from krelcode.execution.tools.builtin.run_command import RunCommandTool

    context = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        tool_descriptor=ToolDescriptor.from_tool(RunCommandTool()),
    )
    ask_request = build_action_approval_request(
        ToolCall("c-ask", "run_command", {"command": "npm install"}),
        context,
        "approval",
    )
    assert ask_request.risk == "high"
    assert ask_request.preview.risk == "high"
    allow_request = build_action_approval_request(
        ToolCall(
            "c-allow", "run_command",
            {"command": "find . -type f | wc -l"},
        ),
        context,
        "approval",
    )
    assert allow_request.risk == "low"
    assert allow_request.preview.risk == "low"
