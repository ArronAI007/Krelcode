"""Unified Harness Action request construction and state-patch commit."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from dataclasses import replace
from typing import Mapping, Protocol

from krelcode.contracts.application import RiskLevel
from krelcode.contracts.context_manifest import ContextManifest
from krelcode.contracts.tool import SideEffectKind, ToolContext, ToolDescriptor, ToolExecutionRuntime, ToolResult
from krelcode.contracts.tool_execution import ActionPatchOperation, ActionRequest, ActionReversibility, ActionResultStatus, ActionStatePatch, ActionStatus, ToolExecutionResult
from krelcode.core.messages import ToolCall
from krelcode.core.events import ActionStateChanged, ArtifactLifecycleChanged
from krelcode.core.events import AgentEvent
from krelcode.contracts.approvals import ActionVerification, action_id_for, approval_path_values, arguments_digest as approval_arguments_digest, verify_action_effect as _verify_action_effect_pure
from krelcode.core.fsutils import file_target_versions
from krelcode.core.commands import RISK_ALLOW, classify_command
from krelcode.contracts.tool_execution import build_security_provenance, sinks_for_tool


class ActionHostPort(Protocol):
    @property
    def current_task_id(self) -> str: ...

    @property
    def current_call_id(self) -> str: ...

    @property
    def current_idempotency_key(self) -> str: ...

    @property
    def _current_turn_id(self) -> str: ...

    @property
    def application_request(self) -> object | None: ...

    @property
    def agent_contract(self) -> object | None: ...

    @property
    def last_context_manifest(self) -> ContextManifest | None: ...


class _ActionEventHostPort(Protocol):
    async def _emit(self, event: AgentEvent) -> None: ...


class _WorkingPatchPort(Protocol):
    def record_tool_result(
        self,
        tool_call: ToolCall,
        result: ToolResult,
        *,
        turn_id: str = "",
    ) -> None: ...

    def upsert(
        self,
        kind: str,
        content: str,
        *,
        id: str | None = None,
        source: str = "agent",
        status: str = "active",
        metadata: Mapping[str, object] | None = None,
    ) -> object | None: ...


def _verify_action_effect(
    action: ActionRequest,
    result: ToolExecutionResult,
) -> ActionVerification:
    workspace_root = action.resource_scope.get("workspace_root")
    versions = file_target_versions(
        approval_path_values(action.arguments),
        workspace_root=(
            Path(str(workspace_root)) if workspace_root else None),
    )
    return _verify_action_effect_pure(
        action,
        result,
        target_versions_after=versions,
    )


def build_action_request(
    host: ActionHostPort,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    context: ToolContext,
) -> ActionRequest:
    side_effect = SideEffectKind(descriptor.side_effect.kind)
    risk = _action_risk(tool_call, descriptor, context, side_effect)
    reversibility = _reversibility(descriptor)
    goal = str(getattr(host.application_request, "goal", "") or "")
    actor = (
        context.principal.subject
        if context.principal is not None else ""
    )
    contract_principal = getattr(host.agent_contract, "principal", None)
    provenance = build_security_provenance(
        getattr(host, "last_context_manifest", None),
        sinks_for_tool(descriptor, tool_call.name),
    )
    return ActionRequest(
        action_id=action_id_for(
            host._current_turn_id, tool_call.id, tool_call.name),
        capability_id=tool_call.name,
        capability_version=descriptor.version,
        task_id=host.current_task_id,
        parent_event_id=host.current_call_id,
        arguments=tool_call.arguments,
        expected_output_schema=dict(descriptor.output_schema),
        actor_id=actor,
        purpose=goal,
        environment={
            "run_mode": context.runtime.run_mode.value,
            "permission_mode": context.runtime.permission_mode.value,
            "sandbox_enabled": context.sandbox_enabled,
            "sandbox_backend": str(
                getattr(context.sandbox, "backend", "none")),
        },
        resource_scope={
            "workspace_root": str(context.workspace_root),
            "tool_source": descriptor.source.value,
            "mcp_server": descriptor.mcp_server or "",
        },
        side_effect=side_effect,
        reversibility=reversibility,
        risk=risk,
        idempotency_key=_idempotency_key(
            tool_call,
            str(getattr(host, "current_idempotency_key", "") or ""),
        ),
        timeout_seconds=descriptor.timeout_seconds,
        requires_approval=(
            side_effect is not SideEffectKind.NONE
            and risk is not RiskLevel.LOW
            and not descriptor.side_effect.idempotent
        ),
        audit_required=True,
        arguments_digest=approval_arguments_digest(tool_call.arguments),
        environment_digest=(
            context.environment.digest
            if context.environment is not None else
            context.governance_decision.sandbox_profile.environment.digest
            if context.governance_decision is not None
            and context.governance_decision.sandbox_profile.environment is not None
            else ""
        ),
        metadata={
            "tool_call_id": tool_call.id,
            "business_idempotency_key": str(
                getattr(host, "current_idempotency_key", "") or ""),
            "delegation_id": context.delegation_id,
            "delegation_digest": context.delegation_digest,
            "principal_digest": context.principal_digest,
        },
        provenance=provenance,
    )


def execution_fence_violation(
    context: ToolContext,
    action: ActionRequest,
) -> str:
    """Fail closed when a mutating action lacks the current write fence."""
    if SideEffectKind(action.side_effect) is SideEffectKind.NONE:
        return ""
    snapshot = context.runtime
    fence_token = str(snapshot.fence_token or "")
    if not fence_token:
        return ""
    validator = snapshot.execution_fence_validator
    if validator is None:
        return "execution fence validator unavailable"
    if not callable(validator):
        return "execution fence validator is invalid"
    try:
        allowed = validator(
            action.task_id,
            execution_epoch=int(snapshot.execution_epoch),
            fence_token=fence_token,
            workspace_id=str(snapshot.workspace_id or ""),
        )
    except Exception as exc:
        return f"execution fence validation failed: {type(exc).__name__}: {exc}"
    return "" if allowed else "execution fence stale or revoked"


def execution_fence_result(
    context: ToolContext,
    action: ActionRequest,
    descriptor: ToolDescriptor,
    runtime: ToolExecutionRuntime,
) -> ToolExecutionResult | None:
    error = execution_fence_violation(context, action)
    if not error:
        return None
    return ToolExecutionResult(
        content=f"Action 被 Execution Fence 拒绝: {error}",
        is_error=True,
        runtime=runtime,
        diagnostics={
            "source": descriptor.source.value,
            "runtime": runtime.value,
            "error_kind": "execution_fence_violation",
            "retryable": False,
            "execution_epoch": context.runtime.execution_epoch,
            "fence_token": context.runtime.fence_token,
        },
    )


def default_action_patch(
    action: ActionRequest,
    tool_call: ToolCall,
    result: ToolExecutionResult,
) -> ActionStatePatch:
    return ActionStatePatch(
        patch_id=f"patch-{action.action_id.removeprefix('action-')}",
        action_id=action.action_id,
        operations=(ActionPatchOperation(
            "tool_result",
            {
                "tool_call_id": tool_call.id,
                "tool_name": tool_call.name,
                "is_error": result.is_error,
            },
        ),),
        metadata={
            "side_effect": SideEffectKind(action.side_effect).value,
            "retryable": result.retryable,
        },
    )


async def emit_action_state(
    host: _ActionEventHostPort,
    action: ActionRequest,
    status: ActionStatus | str,
    *,
    detail: Mapping[str, object] | None = None,
) -> None:
    normalized = ActionStatus(status)
    await host._emit(ActionStateChanged(
        action_id=action.action_id,
        status=normalized.value,
        capability_id=action.capability_id,
        detail={
            "risk": RiskLevel(action.risk).value,
            "side_effect": SideEffectKind(action.side_effect).value,
            "retryable": bool((detail or {}).get("retryable", False)),
            **dict(detail or {}),
        },
    ))
    if normalized in {
        ActionStatus.SUCCEEDED,
        ActionStatus.PARTIAL,
    }:
        raw_artifact_refs = (detail or {}).get("artifact_refs", ())
        artifact_refs = (
            raw_artifact_refs
            if isinstance(raw_artifact_refs, (list, tuple, set))
            else ()
        )
        for artifact_id in artifact_refs:
            artifact = str(
                artifact_id.get("artifact_id")
                if isinstance(artifact_id, Mapping)
                else artifact_id
            ) if isinstance(artifact_id, (str, Mapping)) else ""
            if not artifact:
                continue
            await host._emit(ArtifactLifecycleChanged(
                artifact_id=artifact,
                status="ready",
                kind="artifact",
                task_id=action.task_id,
                action_id=action.action_id,
                digest=(
                    str(artifact_id.get("digest") or "")
                    if isinstance(artifact_id, Mapping) else ""),
                version=(
                    str(artifact_id.get("version") or "")
                    if isinstance(artifact_id, Mapping) else ""),
                summary="action produced artifact",
            ))


def finalize_action_result(
    action: ActionRequest,
    tool_call: ToolCall,
    result: ToolExecutionResult,
    *,
    started_at: float,
    ended_at: float | None = None,
) -> ToolExecutionResult:
    finished = time.time() if ended_at is None else float(ended_at)
    status = ActionResultStatus(result.status)
    if result.is_error and status is ActionResultStatus.SUCCESS:
        status = ActionResultStatus.FAILURE
    patch = result.state_patch or default_action_patch(
        action, tool_call, result)
    return replace(
        result,
        action_id=action.action_id,
        status=status,
        retryable=_retryable(result),
        error_category=str(
            result.error_category
            or result.diagnostics.get("error_kind", "")
        ),
        raw_result_ref=str(
            result.raw_result_ref
            or result.diagnostics.get("raw_result_ref", "")
        ),
        logs_ref=str(
            result.logs_ref or result.diagnostics.get("logs_ref", "")),
        artifact_refs=tuple(dict.fromkeys((
            *result.artifact_refs,
            *(
                (str(result.data.get("artifact_id")),)
                if result.data.get("artifact_id") else ()
            ),
        ))),
        side_effect_observed=(
            SideEffectKind(action.side_effect) is not SideEffectKind.NONE
            and (
                not result.is_error
                or "timeout" in str(result.diagnostics.get("error_kind", ""))
            )
        ),
        executed_actor=action.actor_id,
        environment=dict(action.environment),
        capability_version=action.capability_version,
        started_at=started_at,
        ended_at=finished,
        state_patch=patch,
        evidence={
            **dict(result.evidence),
            "action_request": action.to_dict(),
            "result_status": status.value,
            "verification": _verify_action_effect(action, result).to_dict(),
        },
    )


def _retryable(result: ToolExecutionResult) -> bool:
    if bool(result.diagnostics.get("retryable", False)):
        return True
    return str(result.diagnostics.get("error_kind") or "") in {
        "runtime_exception",
        "timeout",
        "connection_error",
        "rate_limited",
    }


def commit_action_patch(
    store: _WorkingPatchPort,
    patch: ActionStatePatch,
    *,
    tool_call: ToolCall,
    result: ToolResult,
    turn_id: str,
) -> int:
    committed = 0
    for operation in patch.operations:
        if operation.kind == "tool_result":
            store.record_tool_result(tool_call, result, turn_id=turn_id)
            committed += 1
            continue
        if operation.kind == "upsert":
            payload = operation.payload
            kind = str(payload.get("kind") or "").strip()
            content = str(payload.get("content") or "").strip()
            if not kind or not content:
                continue
            metadata = payload.get("metadata")
            store.upsert(
                kind,
                content,
                id=str(payload.get("id") or "") or None,
                source=str(payload.get("source") or "action"),
                status=str(payload.get("status") or "active"),
                metadata=(
                    dict(metadata) if isinstance(metadata, Mapping) else {}),
            )
            committed += 1
    return committed


def _action_id(turn_id: str, call_id: str, capability_id: str) -> str:
    return action_id_for(turn_id, call_id, capability_id)


def _idempotency_key(tool_call: ToolCall, business_operation_id: str = "") -> str:
    payload: dict[str, object] = {
        "name": tool_call.name,
        "arguments": tool_call.arguments,
    }
    if business_operation_id:
        payload["business_operation_id"] = business_operation_id
    return "action-" + _digest(payload)[:16]


def _action_risk(
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    context: ToolContext,
    side_effect: SideEffectKind,
) -> RiskLevel:
    risk = _risk_for_side_effect(side_effect, descriptor.read_only)
    if risk is not RiskLevel.HIGH:
        return risk
    if tool_call.name in {"run_command", "bash", "shell", "exec"}:
        command = str(tool_call.arguments.get("command") or "")
        if command.strip():
            dialect = getattr(
                getattr(context.sandbox, "process_platform", None),
                "shell_dialect", "posix",
            )
            command_risk, _ = classify_command(
                command, shell_dialect=str(dialect or "posix"))
            if command_risk == RISK_ALLOW:
                return RiskLevel.LOW
    return risk


def _risk_for_side_effect(
    side_effect: SideEffectKind,
    read_only: bool,
) -> RiskLevel:
    if read_only or side_effect is SideEffectKind.NONE:
        return RiskLevel.LOW
    if side_effect is SideEffectKind.FILE_MUTATION:
        return RiskLevel.MEDIUM
    return RiskLevel.HIGH


def _reversibility(descriptor: ToolDescriptor) -> ActionReversibility:
    contract = descriptor.side_effect
    if contract.kind is SideEffectKind.NONE:
        return ActionReversibility.REVERSIBLE
    if contract.compensation:
        return ActionReversibility.COMPENSABLE
    return ActionReversibility.IRREVERSIBLE


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


__all__ = [
    "ActionHostPort",
    "build_action_request",
    "commit_action_patch",
    "default_action_patch",
    "emit_action_state",
    "execution_fence_result",
    "execution_fence_violation",
    "finalize_action_result",
]
