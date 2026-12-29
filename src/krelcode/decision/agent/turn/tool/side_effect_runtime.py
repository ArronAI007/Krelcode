"""Runtime projection of tool side effects and confirmation requirements."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, cast

from krelcode.contracts.side_effects import (
    SideEffectCommitPhase,
    SideEffectCommitProtocolError,
    SideEffectIdempotencyCapability,
    SideEffectIdentity,
    SideEffectReplayDecision,
    SideEffectStatus,
    SideEffectSubmissionCertainty,
    TaskSideEffectRecord,
)
from krelcode.contracts.side_effects_derivation import (
    advance_side_effect_commit_phase,
    evaluate_side_effect_replay,
)
from krelcode.contracts.recovery_actions import (
    TaskRecoveryAction,
    plan_compensation_transaction,
)
from krelcode.contracts.checkpoint import CheckpointTrigger
from krelcode.contracts.tool import SideEffectKind, ToolDescriptor
from krelcode.core.events import SideEffectConfirmationRequired, ToolCallCompleted, ToolCallStarted
from krelcode.core.events import AgentEvent
from krelcode.contracts.task_errors import RuntimeSideEffectRecoveryRequired


async def record_side_effect_event(
    runtime: Any,
    event: AgentEvent,
    loop: Any,
) -> None:
    if runtime.task_runtime is None or runtime._query is None:
        return
    if isinstance(event, ToolCallStarted):
        _begin_side_effect_attempt(runtime, loop, event.tool_call)
        return
    if isinstance(event, ToolCallCompleted):
        await _complete_side_effect_attempt(runtime, loop, event)


def _begin_side_effect_attempt(
    runtime: Any,
    loop: Any,
    tool_call: object,
) -> None:
    descriptor = _side_effect_descriptor(loop, tool_call)
    if descriptor is None:
        return
    contract = descriptor.side_effect
    identity = _side_effect_identity(
        runtime, tool_call, contract, loop=loop)
    state = runtime.task_runtime.inspect(runtime._query.task_id)
    existing = next(
        (item for item in state.side_effects
         if item.effect_id == identity.effect_id),
        None,
    )
    if existing is not None:
        replay = evaluate_side_effect_replay((existing,))
        if replay.allowed:
            return
        capability = _idempotency_capability(contract)
        committed_idempotent = (
            SideEffectStatus(existing.status) is SideEffectStatus.COMMITTED
            and contract.replay_safe
            and contract.idempotent
            and bool(existing.idempotency_key)
            and capability is not SideEffectIdempotencyCapability.NONE
        )
        if not committed_idempotent:
            raise RuntimeSideEffectRecoveryRequired(replay)
        return
    capability = _idempotency_capability(contract)
    scope = _idempotency_scope(contract, runtime._query.task_id)
    verified_at = _capability_verified_at(contract)
    external = _external_object_fields(tool_call, contract)
    runtime.task_runtime.record_side_effect(
        runtime._query.task_id,
        TaskSideEffectRecord(
            effect_id=identity.effect_id,
            task_id=runtime._query.task_id,
            kind=SideEffectKind(contract.kind).value,
            resource=_record_effect_resource(tool_call),
            status=SideEffectStatus.PENDING,
            idempotency_key=identity.idempotency_key,
            idempotency_capability=capability,
            idempotency_scope=scope,
            capability_verified_at=verified_at,
            submission_certainty=(
                SideEffectSubmissionCertainty.NOT_SUBMITTED),
            commit_phase=SideEffectCommitPhase.PREPARED,
            attempt_id=identity.attempt_id,
            request_digest=identity.request_digest,
            compensation=contract.compensation,
            external_object_id=str(external["object_id"]),
            external_object_type=str(external["object_type"]),
            external_system=str(external["system"]),
            authoritative_query=cast(
                Mapping[str, object], external["query"]),
            preflight={
                "check": contract.preflight_check,
                "status": "required",
                "confirmed": False,
            },
            metadata={
                "tool_call_id": str(getattr(tool_call, "id", "") or ""),
                "preflight_check": contract.preflight_check,
                "replay_safe": contract.replay_safe,
                "idempotent": contract.idempotent,
                "compensation_tool": contract.compensation_tool,
                "compensation_arguments": dict(
                    contract.compensation_arguments),
                "auto_compensate": contract.auto_compensate,
                "business_idempotency_key": str(
                    getattr(loop, "current_idempotency_key", "") or ""),
            },
        ),
    )
    request_checkpoint = getattr(
        runtime.task_runtime, "request_checkpoint", None)
    checkpoint = (
        request_checkpoint(
            runtime._query.task_id,
            CheckpointTrigger.SIDE_EFFECT_BEFORE,
            reason="side effect intent recorded",
            metadata={
                "effect_id": identity.effect_id,
                "idempotency_key": identity.idempotency_key,
                "side_effect_kind": SideEffectKind(contract.kind).value,
            },
        )
        if callable(request_checkpoint) else None
    )
    if checkpoint is None:
        decision = SideEffectReplayDecision(
            allowed=False,
            reason=(
                "side effect submission blocked: pre-effect checkpoint "
                "was not durably recorded"
            ),
            blocking_effect_ids=(identity.effect_id,),
        )
        runtime.task_runtime.update_side_effect(
            runtime._query.task_id,
            identity.effect_id,
            SideEffectStatus.NOT_APPLIED,
            submission_certainty=(
                SideEffectSubmissionCertainty.NOT_SUBMITTED),
            preflight={
                "confirmed": False,
                "status": "checkpoint_unavailable",
            },
        )
        raise RuntimeSideEffectRecoveryRequired(decision)
    runtime.task_runtime.update_side_effect(
        runtime._query.task_id,
        identity.effect_id,
        SideEffectStatus.PENDING,
        pre_effect_checkpoint_id=checkpoint.checkpoint_id,
        commit_phase=SideEffectCommitPhase.PRE_CHECKPOINT_SAVED,
        preflight={
            "status": "intent_durable",
            "confirmed": False,
            "checkpoint_id": checkpoint.checkpoint_id,
        },
    )


async def _complete_side_effect_attempt(
    runtime: Any,
    loop: Any,
    event: ToolCallCompleted,
) -> None:
    tool_call = event.tool_call
    descriptor = _side_effect_descriptor(loop, tool_call)
    if descriptor is None:
        return
    contract = descriptor.side_effect
    identity = _side_effect_identity(
        runtime, tool_call, contract, loop=loop)
    error_kind = str(event.diagnostics.get("error_kind") or "")
    not_applied = {
        "tool_unavailable",
        "unknown_tool",
        "tool_not_executable",
        "invalid_arguments_json",
        "schema_validation",
        "governance_denied",
        "hook_blocked",
        "contract_approval_missing",
        "permission_denied",
        "policy_exception",
    }
    status = (
        SideEffectStatus.NOT_APPLIED
        if event.is_error and error_kind in not_applied
        else SideEffectStatus.UNKNOWN
        if event.is_error
        else SideEffectStatus.COMMITTED
    )
    output_digest = hashlib.sha256(event.content.encode("utf-8")).hexdigest()
    receipt_id, receipt_digest = _provider_receipt(
        event.data, output_digest, is_error=event.is_error)
    submission_certainty = (
        SideEffectSubmissionCertainty.NOT_SUBMITTED
        if status is SideEffectStatus.NOT_APPLIED
        else SideEffectSubmissionCertainty.CONFIRMED
        if receipt_id and receipt_digest
        else SideEffectSubmissionCertainty.UNKNOWN
    )
    evidence = {
        "tool_call_id": str(getattr(tool_call, "id", "") or ""),
        "output_digest": output_digest,
        "is_error": event.is_error,
        "error_kind": error_kind,
        "idempotent": contract.idempotent,
        "replay_safe": contract.replay_safe,
        "provider_receipt_id": receipt_id,
        "provider_receipt_digest": receipt_digest,
    }
    external = _external_object_fields(
        tool_call, contract, event.data)
    evidence["external_object_id"] = external["object_id"]
    evidence["external_system"] = external["system"]
    state = runtime.task_runtime.inspect(runtime._query.task_id)
    if any(item.effect_id == identity.effect_id for item in state.side_effects):
        current_effect = next(
            item for item in state.side_effects
            if item.effect_id == identity.effect_id)
        commit_phase = SideEffectCommitPhase(current_effect.commit_phase)
        if status is not SideEffectStatus.NOT_APPLIED:
            try:
                advanced = advance_side_effect_commit_phase(
                    current_effect,
                    SideEffectCommitPhase.SUBMITTED,
                    submission_certainty=submission_certainty,
                )
                if receipt_id and receipt_digest:
                    advanced = advance_side_effect_commit_phase(
                        advanced,
                        SideEffectCommitPhase.RECEIPT_RECORDED,
                        receipt_id=receipt_id,
                        receipt_digest=receipt_digest,
                    )
                commit_phase = SideEffectCommitPhase(advanced.commit_phase)
            except SideEffectCommitProtocolError as exc:
                status = SideEffectStatus.UNKNOWN
                submission_certainty = (
                    SideEffectSubmissionCertainty.UNKNOWN)
                error_kind = f"commit_protocol: {exc}"
        runtime.task_runtime.update_side_effect(
            runtime._query.task_id,
            identity.effect_id,
            status,
            external_object_id=str(external["object_id"]),
            external_object_type=str(external["object_type"]),
            external_system=str(external["system"]),
            submission_certainty=submission_certainty,
            provider_receipt_id=receipt_id,
            provider_receipt_digest=receipt_digest,
            commit_phase=commit_phase,
            authoritative_query=cast(
                Mapping[str, object], external["query"]),
            evidence=evidence,
        )
    else:
        runtime.task_runtime.record_side_effect(
            runtime._query.task_id,
            TaskSideEffectRecord(
                effect_id=identity.effect_id,
                task_id=runtime._query.task_id,
                kind=SideEffectKind(contract.kind).value,
                resource=_record_effect_resource(tool_call),
                status=status,
                idempotency_key=identity.idempotency_key,
                idempotency_capability=_idempotency_capability(contract),
                idempotency_scope=_idempotency_scope(
                    contract, runtime._query.task_id),
                capability_verified_at=_capability_verified_at(contract),
                submission_certainty=submission_certainty,
                provider_receipt_id=receipt_id,
                provider_receipt_digest=receipt_digest,
                commit_phase=(
                    SideEffectCommitPhase.PREPARED
                    if status is SideEffectStatus.NOT_APPLIED
                    else SideEffectCommitPhase.SUBMITTED
                ),
                attempt_id=identity.attempt_id,
                request_digest=identity.request_digest,
                compensation=contract.compensation,
                external_object_id=str(external["object_id"]),
                external_object_type=str(external["object_type"]),
                external_system=str(external["system"]),
                authoritative_query=cast(
                    Mapping[str, object], external["query"]),
                preflight={
                    "check": contract.preflight_check,
                    "status": "not_run",
                    "confirmed": False,
                },
                evidence=evidence,
                metadata={
                    "preflight_check": contract.preflight_check,
                    "replay_safe": contract.replay_safe,
                    "idempotent": contract.idempotent,
                    "compensation_tool": contract.compensation_tool,
                    "compensation_arguments": dict(
                        contract.compensation_arguments),
                    "auto_compensate": contract.auto_compensate,
                    "business_idempotency_key": str(
                        getattr(loop, "current_idempotency_key", "") or ""),
                },
            ),
        )
    checkpoint = None
    request_checkpoint = getattr(
        runtime.task_runtime, "request_checkpoint", None)
    if callable(request_checkpoint):
        checkpoint = request_checkpoint(
            runtime._query.task_id,
            CheckpointTrigger.SIDE_EFFECT_AFTER,
            reason="side effect result recorded",
            metadata={
                "effect_id": identity.effect_id,
                "status": status.value,
                "external_object_id": str(external["object_id"]),
                "provider_receipt_id": receipt_id,
                "provider_receipt_digest": receipt_digest,
            },
        )
    if checkpoint is not None and status is not SideEffectStatus.NOT_APPLIED:
        state = runtime.task_runtime.inspect(runtime._query.task_id)
        effect = next(
            item for item in state.side_effects
            if item.effect_id == identity.effect_id)
        try:
            effect = advance_side_effect_commit_phase(
                effect,
                SideEffectCommitPhase.POST_CHECKPOINT_SAVED,
                checkpoint_id=checkpoint.checkpoint_id,
            )
            if (
                status is SideEffectStatus.COMMITTED
                and submission_certainty
                is SideEffectSubmissionCertainty.CONFIRMED
            ):
                effect = advance_side_effect_commit_phase(
                    effect,
                    SideEffectCommitPhase.STATE_COMMITTED,
                )
            runtime.task_runtime.update_side_effect(
                runtime._query.task_id,
                identity.effect_id,
                effect.status,
                post_effect_checkpoint_id=effect.post_effect_checkpoint_id,
                commit_phase=effect.commit_phase,
            )
        except SideEffectCommitProtocolError as exc:
            status = SideEffectStatus.UNKNOWN
            submission_certainty = SideEffectSubmissionCertainty.UNKNOWN
            error_kind = f"commit_protocol: {exc}"
            runtime.task_runtime.update_side_effect(
                runtime._query.task_id,
                identity.effect_id,
                status,
                submission_certainty=submission_certainty,
                preflight={
                    "confirmed": False,
                    "status": "commit_protocol_error",
                    "reason": str(exc),
                },
            )
    elif checkpoint is None and status is SideEffectStatus.COMMITTED:
        status = SideEffectStatus.UNKNOWN
        submission_certainty = SideEffectSubmissionCertainty.UNKNOWN
        error_kind = "post-effect checkpoint unavailable"
        runtime.task_runtime.update_side_effect(
            runtime._query.task_id,
            identity.effect_id,
            status,
            submission_certainty=submission_certainty,
            preflight={
                "confirmed": False,
                "status": "post_checkpoint_unavailable",
            },
        )
    if status is SideEffectStatus.UNKNOWN:
        await _emit_side_effect_confirmation(
            runtime,
            effect_id=identity.effect_id,
            tool_call=tool_call,
            kind=SideEffectKind(contract.kind).value,
            resource=_record_effect_resource(tool_call),
            error_kind=error_kind,
            action_id=str(event.diagnostics.get("action_id") or ""),
        )


async def _emit_side_effect_confirmation(
    runtime: Any,
    *,
    effect_id: str,
    tool_call: object,
    kind: str,
    resource: str,
    error_kind: str,
    action_id: str,
) -> None:
    tool_call_id = str(getattr(tool_call, "id", "") or "")
    runtime.task_runtime.record_event(
        runtime._query.task_id,
        {"effect_id": effect_id, "status": "unknown"},
        event_type="side_effect_confirmation_required",
    )
    await runtime.bus.emit(SideEffectConfirmationRequired(
        effect_id=effect_id,
        task_id=runtime._query.task_id,
        action_id=action_id,
        tool_call_id=tool_call_id,
        kind=kind,
        resource=resource,
        status="unknown",
        reason=f"action ended with unresolved side effect: {error_kind}",
    ))


def _side_effect_descriptor(
    loop: Any,
    tool_call: object,
) -> ToolDescriptor | None:
    name = str(getattr(tool_call, "name", "") or "")
    descriptor = loop.services.core.registry.descriptor(name)
    if descriptor is None:
        return None
    if SideEffectKind(descriptor.side_effect.kind) is SideEffectKind.NONE:
        return None
    return cast(ToolDescriptor, descriptor)


def _side_effect_identity(
    runtime: Any,
    tool_call: object,
    contract: object | None = None,
    *,
    loop: Any = None,
) -> SideEffectIdentity:
    arguments = getattr(tool_call, "arguments", {})
    values = arguments if isinstance(arguments, Mapping) else {}
    # 逻辑操作 ID：工具声明了 operation_id_argument 时用它（跨重试稳定），
    # 未声明或参数缺失时回退到 tool_call_id。
    explicit_operation_id = str(values.get("operation_id") or "").strip()
    logical_operation_id = explicit_operation_id or (
        _configured_argument_value(contract, values, "operation_id_argument")
        if contract is not None else ""
    )
    return SideEffectIdentity.derive(
        task_id=runtime._query.task_id if runtime._query is not None else "",
        turn_id=runtime._query.turn_id if runtime._query is not None else "",
        tool_name=str(getattr(tool_call, "name", "") or ""),
        tool_call_id=str(getattr(tool_call, "id", "") or ""),
        arguments=values,
        logical_operation_id=logical_operation_id,
        business_operation_id=str(
            getattr(loop, "current_idempotency_key", "") or ""),
    )


def _record_effect_resource(tool_call: object) -> str:
    arguments = getattr(tool_call, "arguments", {})
    values = arguments if isinstance(arguments, Mapping) else {}
    name = str(getattr(tool_call, "name", "") or "")
    return str(
        values.get("path")
        or values.get("file_path")
        or values.get("command")
        or name
    )


def _idempotency_capability(
    contract: object,
) -> SideEffectIdempotencyCapability:
    metadata = getattr(contract, "metadata", {})
    metadata_map = metadata if isinstance(metadata, Mapping) else {}
    declared = str(
        getattr(contract, "idempotency_capability", "")
        or metadata_map.get("idempotency_capability")
        or "none"
    ).strip().lower()
    return SideEffectIdempotencyCapability(declared)


def _idempotency_scope(contract: object, task_id: str) -> str:
    metadata = getattr(contract, "metadata", {})
    metadata_map = metadata if isinstance(metadata, Mapping) else {}
    declared = str(
        getattr(contract, "idempotency_scope", "")
        or metadata_map.get("idempotency_scope")
        or ""
    ).strip()
    if declared:
        return declared
    if _idempotency_capability(contract) is not (
        SideEffectIdempotencyCapability.NONE
    ):
        return f"task:{task_id}"
    return ""


def _capability_verified_at(contract: object) -> float:
    metadata = getattr(contract, "metadata", {})
    metadata_map = metadata if isinstance(metadata, Mapping) else {}
    declared = getattr(contract, "capability_verified_at", 0.0)
    try:
        verified_at = float(declared)
    except (TypeError, ValueError):
        verified_at = 0.0
    if verified_at > 0:
        return verified_at
    try:
        metadata_verified_at = float(
            metadata_map.get("capability_verified_at") or 0.0)
    except (TypeError, ValueError):
        metadata_verified_at = 0.0
    if metadata_verified_at > 0:
        return metadata_verified_at
    if metadata_map.get("capability_verified") is True:
        return time.time()
    return 0.0


def _provider_receipt(
    data: Mapping[str, object],
    output_digest: str,
    *,
    is_error: bool,
) -> tuple[str, str]:
    receipt_id = str(
        data.get("provider_receipt_id")
        or data.get("receipt_id")
        or data.get("operation_id")
        or ""
    ).strip()
    receipt_digest = str(
        data.get("provider_receipt_digest")
        or data.get("receipt_digest")
        or ""
    ).strip()
    if receipt_id and not receipt_digest and not is_error:
        receipt_digest = output_digest
    return receipt_id, receipt_digest


def _external_object_fields(
    tool_call: object,
    contract: object,
    data: Mapping[str, object] | None = None,
) -> dict[str, object]:
    arguments = getattr(tool_call, "arguments", {})
    values = arguments if isinstance(arguments, Mapping) else {}
    result = data if isinstance(data, Mapping) else {}
    metadata = getattr(contract, "metadata", {})
    metadata_map = metadata if isinstance(metadata, Mapping) else {}
    kind = SideEffectKind(
        getattr(contract, "kind", SideEffectKind.NONE)).value
    explicit_id = str(
        result.get("external_object_id")
        or result.get("change_id")
        or result.get("ticket_id")
        or result.get("object_id")
        or _configured_result_value(
            contract, result, "operation_id_result_field")
        or _configured_argument_value(
            contract, values, "operation_id_argument")
        or ""
    )
    resource = _record_effect_resource(tool_call)
    object_id = explicit_id or (
        resource if kind in {"file_mutation", "external_state"} else "")
    system = str(
        result.get("external_system")
        or getattr(contract, "authoritative_system", "")
        or metadata_map.get("authoritative_system")
        or ("workspace" if kind == "file_mutation" else kind)
    )
    object_type = str(
        result.get("external_object_type")
        or getattr(contract, "authoritative_object_type", "")
        or metadata_map.get("authoritative_object_type")
        or ("workspace_file" if kind == "file_mutation" else "")
    )
    raw_query = (
        getattr(contract, "authoritative_query", None)
        or metadata_map.get("authoritative_query")
    )
    query = dict(raw_query) if isinstance(raw_query, Mapping) else {
        "operation": "read",
        "arguments": {},
    }
    if kind == "file_mutation" and not query.get("arguments"):
        query["arguments"] = {
            "expected_digest": str(
                values.get("expected_digest")
                or values.get("old_digest")
                or ""
            ),
        }
    return {
        "object_id": object_id,
        "object_type": object_type,
        "system": system,
        "query": query,
    }


def _configured_argument_value(
    contract: object,
    arguments: Mapping[str, object],
    attribute: str,
) -> str:
    field_name = str(getattr(contract, attribute, "") or "").strip()
    return str(arguments.get(field_name) or "") if field_name else ""


def _configured_result_value(
    contract: object,
    result: Mapping[str, object],
    attribute: str,
) -> str:
    field_name = str(getattr(contract, attribute, "") or "").strip()
    return str(result.get(field_name) or "") if field_name else ""




@dataclass(frozen=True)
class CompensationTransactionResult:
    attempted: tuple[str, ...] = ()
    compensated: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    requires_user: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "attempted": list(self.attempted),
            "compensated": list(self.compensated),
            "failed": list(self.failed),
            "skipped": list(self.skipped),
            "requires_user": list(self.requires_user),
            "errors": list(self.errors),
        }


async def run_compensation_transaction(
    task_runtime: object,
    task_id: str,
    *,
    execute: Callable[
        [str, Mapping[str, object]], Awaitable[object]
    ] | None = None,
) -> CompensationTransactionResult:
    """Execute the opt-in reverse-order compensation plan for one task."""
    inspect = getattr(task_runtime, "inspect", None)
    if not callable(inspect):
        raise TypeError("task_runtime.inspect unavailable")
    state = inspect(task_id)
    decisions = plan_compensation_transaction(
        tuple(getattr(state, "side_effects", ())))
    attempted: list[str] = []
    compensated: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    requires_user: list[str] = []
    errors: list[str] = []
    for decision in decisions:
        if decision.action is not TaskRecoveryAction.COMPENSATE:
            if decision.requires_user:
                requires_user.append(decision.effect_id)
            else:
                skipped.append(decision.effect_id)
            continue
        if execute is None:
            requires_user.append(decision.effect_id)
            errors.append(
                f"no compensation executor for {decision.effect_id}")
            continue
        attempted.append(decision.effect_id)
        error = ""
        success = False
        try:
            result = await execute(
                decision.tool_name, dict(decision.arguments))
            if isinstance(result, bool):
                success = result
            else:
                success = not bool(getattr(result, "is_error", False))
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        update = getattr(task_runtime, "update_side_effect", None)
        if callable(update):
            try:
                update(
                    task_id,
                    decision.effect_id,
                    (
                        SideEffectStatus.COMPENSATED
                        if success else SideEffectStatus.COMPENSATION_FAILED
                    ),
                    compensation=decision.tool_name,
                    evidence={
                        "compensation_tool": decision.tool_name,
                        "compensation_success": success,
                        "compensation_error": error,
                        "source": "compensation_transaction",
                    },
                )
            except Exception as exc:
                success = False
                error = error or f"update failed: {type(exc).__name__}: {exc}"
        if success:
            compensated.append(decision.effect_id)
        else:
            failed.append(decision.effect_id)
            if error:
                errors.append(error)
    outcome = CompensationTransactionResult(
        attempted=tuple(attempted),
        compensated=tuple(compensated),
        failed=tuple(failed),
        skipped=tuple(skipped),
        requires_user=tuple(requires_user),
        errors=tuple(errors),
    )
    record_event = getattr(task_runtime, "record_event", None)
    if callable(record_event):
        try:
            record_event(
                task_id,
                outcome.to_dict(),
                event_type="compensation_transaction",
            )
        except Exception:
            pass
    return outcome


__all__ = [
    "CompensationTransactionResult",
    "record_side_effect_event",
    "run_compensation_transaction",
]
