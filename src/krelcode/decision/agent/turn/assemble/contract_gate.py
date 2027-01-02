"""Contract governance preflight and fail-closed acceptance gate."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Awaitable, Callable, Mapping, Optional, Sequence

from krelcode.contracts.acceptance import (
    AcceptanceEvaluatorPort,
    AcceptanceResult,
    AcceptanceStatus,
)
from krelcode.contracts.agent import AgentContract
from krelcode.contracts.application import ApplicationRequest
from krelcode.contracts.artifact import ArtifactStorePort
from krelcode.contracts.storage_scope import StorageAccessScope
from krelcode.contracts.governance import (
    AuditCorrelation,
    ControlPlanePort,
    GovernanceRequest,
    SandboxProfile,
    SandboxResourceLimits,
)
from krelcode.contracts.loop import VerificationGap
from krelcode.contracts.plan_control import PlanControl
from krelcode.contracts.tool import ToolContext
from krelcode.contracts.verification import VerificationLevel, VerifierPort
from krelcode.decision.agent.context.context_checkpoint_workspace import workspace_fingerprint
from krelcode.core.context_events import DecisionRecorded
from krelcode.core.events import AcceptanceEvaluated, SecurityDecisionRecorded
from krelcode.core.events import AgentEvent
from krelcode.core.messages import ImageRef, Message
from .acceptance import (
    AcceptanceGateError,
    AcceptanceReviewRequired,
    acceptance_evidence_from_history,
    deliverable_evidence_from_contract,
)
from ..replay.verification_chain import apply_verification_policy
from .plan_verification import apply_plan_completion

EmitEvent = Callable[[AgentEvent], Awaitable[None]]


class AgentContractDenied(RuntimeError):
    """The frozen Agent Contract failed governance preflight."""


async def preflight_agent_contract(
    tool_context: ToolContext,
    contract: AgentContract,
    control_plane: Optional[ControlPlanePort],
    emit: EmitEvent,
) -> None:
    if control_plane is None:
        return
    runtime = tool_context.runtime
    if contract.authority.allowed_tools is not None:
        runtime = replace(
            runtime,
            tool_allowlist=frozenset(contract.authority.allowed_tools),
        )
    if contract.authority.allowed_mcp_servers is not None:
        runtime = replace(
            runtime,
            mcp_allowlist=frozenset(contract.authority.allowed_mcp_servers),
            alive_mcp_servers=frozenset(
                contract.authority.allowed_mcp_servers),
            mcp_health_known=True,
        )
    request = GovernanceRequest(
        identity=tool_context.principal,
        local_policy=tool_context.local_policy,
        runtime=runtime,
        action="agent.contract.admit",
        resource=contract.contract_id,
        workspace_root=tool_context.workspace_root,
        sandbox_profile=_sandbox_profile(contract),
        authority=contract.authority,
        audit=AuditCorrelation(
            correlation_id=contract.contract_id,
            session_id=runtime.session_id or "",
            turn_id=runtime.turn_id or "",
            request_id=contract.contract_id,
            trace_id=contract.contract_hash[:32],
        ),
        metadata={
            "contract_hash": contract.contract_hash,
            "deliverable_count": len(contract.deliverables.requirements),
            "acceptance_enforced": contract.enforce_acceptance,
        },
    )
    decision = await control_plane.evaluate(request)
    await emit(SecurityDecisionRecorded(
        contract.contract_id,
        decision.security_decision.to_dict(),
    ))
    await emit(DecisionRecorded(
        decision_id=f"contract-preflight:{contract.contract_id}",
        kind="contract_security",
        candidates=("allow", "deny"),
        chosen=str(decision.security_decision.decision),
        reason=str(decision.security_decision.reason or decision.reason or ""),
        policy=str(decision.security_decision.policy_id or ""),
        evidence_digest=str(contract.contract_hash[:32]),
        actor="governance.contract",
        turn_id=str(tool_context.runtime.turn_id or ""),
        session_id=str(tool_context.runtime.session_id or ""),
        metadata={"allowed": bool(decision.allowed)},
    ))
    if not decision.allowed:
        raise AgentContractDenied(
            "AgentContract 未通过治理预检: "
            + (decision.reason or "denied"))


async def admit_agent_contract(
    tool_context: ToolContext,
    contract: AgentContract,
    control_plane: Optional[ControlPlanePort],
    emit: EmitEvent,
    *,
    text: str,
    images: Sequence[ImageRef] = (),
) -> None:
    validate_agent_contract_inputs(contract, text, images)
    await preflight_agent_contract(
        tool_context, contract, control_plane, emit)


def validate_agent_contract_inputs(
    contract: AgentContract,
    text: str,
    images: Sequence[ImageRef] = (),
) -> None:
    errors = contract.validate_inputs(text, images)
    if errors:
        raise ValueError(
            "AgentContract 输入校验失败: " + "; ".join(errors))


async def evaluate_contract_acceptance(
    *,
    contract: Optional[AgentContract],
    request: Optional[ApplicationRequest],
    evaluator: Optional[AcceptanceEvaluatorPort],
    final_response: str,
    history: Sequence[Message],
    workspace_root: Path,
    artifact_store: Optional[ArtifactStorePort],
    emit: EmitEvent,
    turn_id: str = "",
    verification_ports: Optional[
        Mapping[VerificationLevel | str, VerifierPort]
    ] = None,
    plan_control: Optional[PlanControl] = None,
    artifact_scope: Optional[StorageAccessScope] = None,
) -> Optional[AcceptanceResult]:
    if request is None or evaluator is None:
        return None
    workspace_version = workspace_fingerprint(workspace_root).as_dict()
    evidence = list(acceptance_evidence_from_history(
        history,
        workspace_version=workspace_version,
    ))
    if contract is not None:
        evidence.extend(deliverable_evidence_from_contract(
            contract,
            workspace_root,
            final_response,
            artifact_store=artifact_store,
            workspace_version=workspace_version,
            scope=artifact_scope,
        ))
    result = evaluator.evaluate(
        request,
        final_response,
        tuple(evidence),
        contract=contract,
    )
    result = apply_plan_completion(result, plan_control)
    result = await apply_verification_policy(
        result=result,
        request=request,
        turn_id=turn_id,
        final_response=final_response,
        ports=verification_ports,
    )
    await emit(AcceptanceEvaluated(result.as_dict()))
    await emit(DecisionRecorded(
        decision_id=f"acceptance:{turn_id or (contract.contract_id if contract is not None else 'turn')}",
        kind="acceptance",
        candidates=("passed", "needs_review", "failed"),
        chosen=result.status.value,
        reason=str(result.reason or "")[:300],
        policy="contract_acceptance",
        evidence_digest=str(getattr(result, "final_response_hash", "") or ""),
        actor="acceptance.evaluator",
        turn_id=turn_id,
        metadata={"checked": len(result.checks), "policy": "verification"},
    ))
    return result


def enforce_contract_acceptance(
    contract: Optional[AgentContract],
    result: Optional[AcceptanceResult],
) -> None:
    if (
        contract is not None
        and contract.enforce_acceptance
        and result is not None
        and result.status is not AcceptanceStatus.PASSED
    ):
        if result.status is AcceptanceStatus.NEEDS_REVIEW:
            raise AcceptanceReviewRequired(result)
        raise AcceptanceGateError(result)


def contract_verification_gaps(
    result: Optional[AcceptanceResult],
) -> tuple[VerificationGap, ...]:
    if result is None:
        return ()
    retryable = result.status is AcceptanceStatus.FAILED
    gaps: list[VerificationGap] = []
    for check in result.checks:
        if check.passed:
            continue
        code = (
            "deliverable_missing"
            if check.criterion.startswith("deliverable:")
            else "evidence_missing"
        )
        observation_ids = tuple(
            str(item.metadata.get("observation_id") or "")
            for item in check.evidence
            if item.metadata.get("observation_id")
        )
        gaps.append(VerificationGap(
            criterion=check.criterion,
            message=check.reason or f"验收条件未满足: {check.criterion}",
            retryable=retryable,
            code=code,
            observation_ids=observation_ids,
            suggested_action=(
                "Repair the missing deliverable and re-run verification."
                if code == "deliverable_missing"
                else "Collect the required evidence and retry the task."
            ),
        ))
    if not gaps and retryable:
        gaps.append(VerificationGap(
            criterion="acceptance",
            message=result.reason or "任务验收未通过",
            retryable=True,
            code="acceptance_failed",
            suggested_action="Address the verification failure and retry.",
        ))
    return tuple(gaps)


def _sandbox_profile(contract: AgentContract) -> SandboxProfile:
    sandbox = contract.sandbox
    return SandboxProfile(
        name=sandbox.profile,
        backend=sandbox.backend,
        enabled=sandbox.enabled,
        network=sandbox.network,
        permission_profile=sandbox.permission_profile,
        write_scope=sandbox.write_scope,
        resource_limits=SandboxResourceLimits(
            cpu_seconds=sandbox.cpu_seconds,
            memory_mb=sandbox.memory_mb,
            storage_mb=sandbox.storage_mb,
            process_limit=sandbox.process_limit,
        ),
    )


__all__ = [
    "AgentContractDenied",
    "admit_agent_contract",
    "contract_verification_gaps",
    "enforce_contract_acceptance",
    "evaluate_contract_acceptance",
    "preflight_agent_contract",
    "validate_agent_contract_inputs",
]
