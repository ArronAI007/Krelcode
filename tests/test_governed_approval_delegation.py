"""Verified principals, delegation revocation and durable approvals."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from krelcode.contracts.approval_consumption import (
    ApprovalConsumptionConflict,
    ApprovalConsumptionStoreError,
    ApprovalGrantConsumptionStatus,
)
from krelcode.contracts.agent_authority import AuthorityEnvelope
from krelcode.contracts.application import ApplicationRequestFactory
from krelcode.contracts.approvals import (
    arguments_digest,
    ApprovalScope,
)
from krelcode.contracts.delegation import DelegationContract, DelegationScope
from krelcode.contracts.delegation_verification import (
    issue_delegation_grant,
    verify_delegation_contract,
)
from krelcode.contracts.gateway_decision import GatewayDependencyMode
from krelcode.contracts.gateway_request import AgentGatewayRequest, GatewayContext
from krelcode.contracts.governance import GovernanceDecision
from krelcode.contracts.principal import (
    PrincipalVerificationSource,
    VerifiedPrincipal,
)
from krelcode.contracts.runtime_state import RuntimeTaskState, RuntimeTaskStatus
from krelcode.contracts.runtime_task import RuntimeTask
from krelcode.contracts.runtime_ports import RuntimeTaskExecutorPort, RuntimeTaskHandle, RuntimeTaskRuntimePort
from krelcode.contracts.tool import (
    SideEffectKind,
    ToolContext,
    ToolDescriptor,
    ToolExecutionRuntime,
    ToolSideEffectContract,
)
from krelcode.contracts.tool_execution import ActionRequest, ToolExecutionResult
from krelcode.contracts.waiting import WaitRecord, WaitTimeoutAction
from krelcode.core.messages import ToolCall
from krelcode.scheduling.gateway.agent import AgentGateway
from krelcode.scheduling.gateway.audit import InMemoryGatewayAudit
from krelcode.scheduling.gateway.quota import InMemoryGatewayQuota
from krelcode.execution.safety.approval_context import build_action_approval_request, grant_approval, validate_approval_grant
from krelcode.execution.safety.policy import ToolPermissionPolicy
from krelcode.state.storage.approval_cases import LocalApprovalCaseStore
from krelcode.state.storage.approval_consumptions import LocalApprovalGrantConsumptionStore
from krelcode.state.storage.delegation_grants import LocalDelegationGrantStore
from krelcode.state.storage.wait_store import LocalWaitRecordStore
from krelcode.decision.agent.turn.tool.wait_projection import record_wait_record
from krelcode.decision.agent.turn.tool.approval_runtime import reserve_approval_consumption, settle_approval_consumption


class _Executor(RuntimeTaskExecutorPort):
    async def execute(self, task: RuntimeTask) -> str:
        return "ok"


class _Handle(RuntimeTaskHandle):
    def __init__(self, task: RuntimeTask) -> None:
        self._task_id = task.runtime_execution_id
        self._turn_id = task.turn_id

    @property
    def task_id(self) -> str:
        return self._task_id

    @property
    def turn_id(self) -> str:
        return self._turn_id

    @property
    def state(self) -> RuntimeTaskState:
        return RuntimeTaskState(
            self._task_id,
            self._turn_id,
            RuntimeTaskStatus.RUNNING,
            business_task_id="business-1",
            runtime_execution_id=self._task_id,
            attribution_status="attributed",
        )

    @property
    def done(self) -> bool:
        return False

    async def wait(self) -> str:
        return "ok"

    async def cancel(self) -> None:
        return None

    async def pause(self) -> bool:
        return True

    async def resume(self) -> bool:
        return True


class _Runtime(RuntimeTaskRuntimePort):
    def __init__(self) -> None:
        self.submitted = False

    def submit(self, task: RuntimeTask, executor: RuntimeTaskExecutorPort):
        del executor
        self.submitted = True
        return _Handle(task)

    async def cancel(self, task_id: str) -> bool:
        del task_id
        return True

    async def pause(self, task_id: str) -> bool:
        del task_id
        return True

    async def resume(self, task_id: str) -> bool:
        del task_id
        return True

    def inspect(self, task_id: str) -> RuntimeTaskState:
        raise KeyError(task_id)

    def state_ref(self, task_id: str):
        raise KeyError(task_id)

    def checkpoint(self, task_id: str):
        del task_id
        return None

    def record_checkpoint(self, task_id: str, checkpoint: object):
        del checkpoint
        raise KeyError(task_id)


def _verified() -> VerifiedPrincipal:
    return VerifiedPrincipal(
        principal_id="alice",
        tenant_id="tenant-a",
        auth_method="sso",
        source=PrincipalVerificationSource.RUNTIME_CONTEXT,
        trust_domain="runtime",
        authenticated=True,
        scopes=("coding",),
    )


def test_agent_gateway_enterprise_rejects_local_and_audits() -> None:
    audit = InMemoryGatewayAudit()
    gateway = AgentGateway(
        _Runtime(),
        default_executor=_Executor(),
        quota=InMemoryGatewayQuota(),
        audit=audit,
        dependency_mode=GatewayDependencyMode.STRICT,
        enterprise_mode=True,
    )
    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(request_id="local-request"),
        message="implement",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="implement"),
    )))
    assert result.accepted is False
    assert "local" in result.reason
    assert audit.records[-1].action == "agent.identity_deny"


def test_agent_gateway_enterprise_accepts_verified_principal() -> None:
    runtime = _Runtime()
    audit = InMemoryGatewayAudit()
    gateway = AgentGateway(
        runtime,
        default_executor=_Executor(),
        quota=InMemoryGatewayQuota(),
        audit=audit,
        allowed_agents=("default",),
        dependency_mode=GatewayDependencyMode.STRICT,
        enterprise_mode=True,
    )
    result = asyncio.run(gateway.submit(AgentGatewayRequest(
        context=GatewayContext(
            request_id="verified-request",
            principal_id="alice",
            tenant_id="tenant-a",
            task_id="business-1",
            execution_id="execution-1",
            verified_principal=_verified(),
        ),
        message="implement",
        application=ApplicationRequestFactory.from_input_source(
            "sdk", goal="implement"),
    )))
    assert result.accepted
    assert runtime.submitted
    assert result.business_task_id == "business-1"
    submitted = next(
        item for item in audit.records
        if item.action == "agent.submit"
    )
    assert submitted.principal_digest == _verified().identity_digest
    assert submitted.principal_source == "runtime_context"


def test_delegation_permissions_narrow_and_revoke(
    tmp_path: Path,
) -> None:
    contract = DelegationContract(
        objective="review",
        scope=DelegationScope(
            read_paths=("src",),
            write_paths=(),
        ),
    )
    parent = AuthorityEnvelope(
        allowed_tools=("read_file",),
        allowed_systems=("workspace",),
    )
    requested = AuthorityEnvelope(
        allowed_tools=("read_file",),
        allowed_systems=("workspace",),
        allowed_read_paths=("src",),
    )
    grant = issue_delegation_grant(
        contract,
        issuer_principal_id="alice",
        issuer_tenant_id="tenant-a",
        audience="reviewer",
        authority=requested,
        now=100.0,
        ttl_seconds=100.0,
    )
    verification = verify_delegation_contract(
        contract,
        grant,
        parent_authority=parent,
        requested_authority=requested,
        expected_audience="reviewer",
        now=101.0,
    )
    assert verification.valid
    assert verification.effective_authority is not None
    assert verification.effective_authority.allowed_tools == ("read_file",)

    excess = verify_delegation_contract(
        contract,
        grant,
        parent_authority=parent,
        requested_authority=AuthorityEnvelope(
            allowed_tools=("write_file",),
            allowed_systems=("workspace",),
        ),
        expected_audience="reviewer",
        now=101.0,
    )
    assert excess.valid is False
    assert any("超出父权限" in item for item in excess.reasons)

    store = LocalDelegationGrantStore(tmp_path / "grants.json")
    store.put(grant)
    assert store.revoke(grant.grant_id, revoked_at=102.0)
    revoked = verify_delegation_contract(
        contract,
        store.get(grant.grant_id) or grant,
        parent_authority=parent,
        requested_authority=requested,
        expected_audience="reviewer",
        now=103.0,
    )
    assert revoked.valid is False
    assert any("revoked" in item for item in revoked.reasons)


def test_policy_persists_approval_case_and_metrics(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.txt"
    target.write_text("old\n", encoding="utf-8")
    store = LocalApprovalCaseStore(tmp_path / "cases.json")
    policy = ToolPermissionPolicy(
        approver=lambda _call, _reason: "yes",
        workspace_root=tmp_path,
        review_writes=True,
        approval_case_store=store,
    )
    context = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        tool_descriptor=ToolDescriptor(
            side_effect=ToolSideEffectContract(
                kind=SideEffectKind.FILE_MUTATION,
                replay_safe=False,
                idempotent=False,
            ),
        ),
        principal=_Principal(),
        principal_digest="principal-1",
        delegation_id="delegation-1",
        delegation_digest="delegation-hash",
    )
    decision = asyncio.run(policy.check(
        ToolCall("case-call", "write_file", {
            "path": "target.txt",
            "content": "new\n",
        }),
        context,
    ))
    assert decision.allowed
    case = store.get("case-call")
    assert case is not None
    assert case.status.value == "approved"
    assert case.grant is not None
    assert case.delegation_id == "delegation-1"
    metrics = store.metrics(now=time.time())
    assert metrics.approved == 1
    assert LocalApprovalCaseStore(tmp_path / "cases.json").get(
        "case-call") is not None


def test_approval_revalidation_checks_identity_and_delegation(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.txt"
    target.write_text("old\n", encoding="utf-8")
    context = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        tool_descriptor=ToolDescriptor(
            side_effect=ToolSideEffectContract(
                kind=SideEffectKind.FILE_MUTATION,
                replay_safe=False,
                idempotent=False,
            ),
        ),
        principal=_Principal(),
        principal_digest="principal-1",
        delegation_id="delegation-1",
        delegation_digest="delegation-hash",
    )
    call = ToolCall("call-1", "write_file", {
        "path": "target.txt",
        "content": "new\n",
    })
    request = build_action_approval_request(call, context, "write")
    grant = grant_approval(request, approver_id="reviewer")
    action = ActionRequest(
        action_id=request.action_id,
        capability_id="write_file",
        arguments=call.arguments,
        arguments_digest=arguments_digest(call.arguments),
        preview_id=request.preview.preview_id,
        preview_digest=request.preview.digest,
        environment_digest=request.preview.environment_digest,
        target_versions=dict(request.preview.target_versions),
        resource_scope={"workspace_root": str(tmp_path)},
        approval_grant_id=grant.grant_id,
        approval_scope=ApprovalScope.ONCE.value,
    )
    validation = validate_approval_grant(
        grant,
        action,
        actor_id="mallory",
        tenant_id="tenant-a",
        principal_digest="changed-principal",
        delegation_id="delegation-1",
        delegation_digest="changed-hash",
    )
    assert validation.valid is False
    assert any("主体" in item for item in validation.errors)
    assert any("身份摘要" in item for item in validation.errors)
    assert any("委托合同" in item for item in validation.errors)


def test_approval_wait_links_case_and_times_out_fail(
    tmp_path: Path,
) -> None:
    wait_store = LocalWaitRecordStore(tmp_path / "waits.json")
    record = record_wait_record(
        wait_store,
        task_id="task-1",
        session_id="session-1",
        wait={
            "kind": "approval",
            "request_id": "approval-1",
            "metadata": {"approval_case_id": "approval-1"},
        },
        continuation=None,
    )
    assert record is not None
    assert record.approval_case_id == "approval-1"
    assert record.timeout_action is WaitTimeoutAction.FAIL


def test_approval_metrics_cover_pending_expiry_reapproval_and_resume_failure(
    tmp_path: Path,
) -> None:
    store = LocalApprovalCaseStore(tmp_path / "cases.json")
    context = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        tool_descriptor=ToolDescriptor(),
        principal=_Principal(),
    )
    request = build_action_approval_request(
        ToolCall("metrics-call", "write_file", {
            "path": "target.txt",
            "content": "x",
        }),
        context,
        "review",
    )
    case = store.create(request)
    store.bind_wait(case.case_id, "wait-1")
    store.record_resume_failure(case.case_id)
    pending = store.metrics(now=case.created_at + 10)
    assert pending.pending == 1
    assert pending.pending_age_seconds_avg == 10
    assert pending.resume_failures == 1
    store.reapproval(case.case_id, "changed")
    assert store.metrics().reapproval_required == 1


def test_grant_consumption_is_atomic_and_single_use(
    tmp_path: Path,
) -> None:
    store = LocalApprovalGrantConsumptionStore(
        tmp_path / "consumptions.json")
    first = store.reserve(
        grant_id="grant-1",
        case_id="case-1",
        action_id="action-1",
        idempotency_key="idem-1",
    )
    with pytest.raises(ApprovalConsumptionConflict):
        store.reserve(
            grant_id="grant-1",
            case_id="case-1",
            action_id="action-1",
            idempotency_key="idem-1",
        )
    with pytest.raises(ApprovalConsumptionConflict):
        store.reserve(
            grant_id="grant-1",
            case_id="case-2",
            action_id="action-2",
            idempotency_key="idem-2",
        )
    consumed = store.settle(
        "grant-1",
        status=ApprovalGrantConsumptionStatus.CONSUMED,
        result_digest="result-hash",
        side_effect_status="committed",
    )
    assert consumed.status is ApprovalGrantConsumptionStatus.CONSUMED
    with pytest.raises(ApprovalConsumptionConflict):
        store.reserve(
            grant_id="grant-1",
            case_id="case-1",
            action_id="action-1",
            idempotency_key="idem-1",
        )
    reloaded = LocalApprovalGrantConsumptionStore(
        tmp_path / "consumptions.json")
    assert reloaded.get("grant-1") == consumed
    reloaded.reserve(
        grant_id="grant-2",
        case_id="case-2",
        action_id="action-2",
        idempotency_key="idem-2",
    )
    unknown = reloaded.settle(
        "grant-2",
        status=ApprovalGrantConsumptionStatus.UNKNOWN_HOLD,
        side_effect_status="unknown",
    )
    assert unknown.status is ApprovalGrantConsumptionStatus.UNKNOWN_HOLD
    with pytest.raises(ApprovalConsumptionConflict):
        reloaded.settle(
            "grant-2",
            status=ApprovalGrantConsumptionStatus.RELEASED,
        )


def test_grant_consumption_is_atomic_across_store_instances(
    tmp_path: Path,
) -> None:
    path = tmp_path / "consumptions.json"

    def reserve(index: int) -> str:
        store = LocalApprovalGrantConsumptionStore(path)
        try:
            store.reserve(
                grant_id="grant-shared",
                case_id="case-shared",
                action_id=f"action-{index}",
                idempotency_key=f"idem-{index}",
            )
        except ApprovalConsumptionConflict:
            return ""
        return f"action-{index}"

    with ThreadPoolExecutor(max_workers=8) as pool:
        winners = [
            value for value in pool.map(reserve, range(8)) if value
        ]

    assert len(winners) == 1
    persisted = LocalApprovalGrantConsumptionStore(path).for_action(
        winners[0])
    assert persisted is not None
    assert persisted.status is ApprovalGrantConsumptionStatus.RESERVED


def test_corrupt_grant_consumption_state_fails_closed(
    tmp_path: Path,
) -> None:
    path = tmp_path / "consumptions.json"
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ApprovalConsumptionStoreError):
        LocalApprovalGrantConsumptionStore(path)


def test_action_reserves_and_settles_single_use_grant(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.txt"
    target.write_text("old\n", encoding="utf-8")
    context = ToolContext(
        workspace_root=tmp_path,
        sandbox_enabled=False,
        tool_descriptor=ToolDescriptor(
            side_effect=ToolSideEffectContract(
                kind=SideEffectKind.FILE_MUTATION,
                replay_safe=False,
                idempotent=False,
            ),
        ),
        principal=_Principal(),
        principal_digest="principal-1",
    )
    call = ToolCall("consume-call", "write_file", {
        "path": "target.txt",
        "content": "new\n",
    })
    request = build_action_approval_request(call, context, "write")
    grant = grant_approval(request, approver_id="reviewer")
    action = ActionRequest(
        action_id=request.action_id,
        capability_id="write_file",
        arguments=call.arguments,
        arguments_digest=arguments_digest(call.arguments),
        idempotency_key="idem-consume",
    )
    store = LocalApprovalGrantConsumptionStore(
        tmp_path / "consumptions.json")
    host = SimpleNamespace(approval_consumption_store=store)
    approved, error = asyncio.run(reserve_approval_consumption(
        host,
        action,
        grant,
        GovernanceDecision(allowed=True),
        call,
        context.tool_descriptor or ToolDescriptor(),
        ToolExecutionRuntime.LOCAL,
    ))
    assert error is None
    assert approved is not None
    assert approved.approval_consumption_id
    result = ToolExecutionResult(
        content="ok",
        action_id=approved.action_id,
        status="success",
    )
    settled = asyncio.run(settle_approval_consumption(host, result))
    assert settled["status"] == "consumed"


class _Principal:
    subject = "alice"
    tenant_id = "tenant-a"
    auth_method = "sso"
    identity_digest = "principal-1"
