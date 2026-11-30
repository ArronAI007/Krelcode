"""Runtime projection of tool side effects and confirmation requirements."""

from __future__ import annotations

import hashlib
from typing import Any, Mapping, cast

from ...contracts.task_lifecycle import SideEffectIdentity, TaskSideEffectRecord
from ...contracts.task_lifecycle import SideEffectStatus
from ...contracts.checkpoint import CheckpointTrigger
from ...contracts.tool import SideEffectKind, ToolDescriptor
from ...core.events import (
    AgentEvent,
    SideEffectConfirmationRequired,
    ToolCallCompleted,
    ToolCallStarted,
)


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
    identity = _side_effect_identity(runtime, tool_call)
    state = runtime.task_runtime.inspect(runtime._query.task_id)
    if any(item.effect_id == identity.effect_id for item in state.side_effects):
        return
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
            },
        ),
    )
    request_checkpoint = getattr(
        runtime.task_runtime, "request_checkpoint", None)
    if callable(request_checkpoint):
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
    identity = _side_effect_identity(runtime, tool_call)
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
    evidence = {
        "tool_call_id": str(getattr(tool_call, "id", "") or ""),
        "output_digest": hashlib.sha256(
            event.content.encode("utf-8")).hexdigest(),
        "is_error": event.is_error,
        "error_kind": error_kind,
        "idempotent": contract.idempotent,
        "replay_safe": contract.replay_safe,
    }
    external = _external_object_fields(
        tool_call, contract, event.data)
    evidence["external_object_id"] = external["object_id"]
    evidence["external_system"] = external["system"]
    state = runtime.task_runtime.inspect(runtime._query.task_id)
    if any(item.effect_id == identity.effect_id for item in state.side_effects):
        runtime.task_runtime.update_side_effect(
            runtime._query.task_id,
            identity.effect_id,
            status,
            external_object_id=str(external["object_id"]),
            external_object_type=str(external["object_type"]),
            external_system=str(external["system"]),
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
                },
            ),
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
    request_checkpoint = getattr(
        runtime.task_runtime, "request_checkpoint", None)
    if callable(request_checkpoint):
        request_checkpoint(
            runtime._query.task_id,
            CheckpointTrigger.SIDE_EFFECT_AFTER,
            reason="side effect result recorded",
            metadata={
                "effect_id": identity.effect_id,
                "status": status.value,
                "external_object_id": str(external["object_id"]),
            },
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
) -> SideEffectIdentity:
    arguments = getattr(tool_call, "arguments", {})
    return SideEffectIdentity.derive(
        task_id=runtime._query.task_id if runtime._query is not None else "",
        turn_id=runtime._query.turn_id if runtime._query is not None else "",
        tool_name=str(getattr(tool_call, "name", "") or ""),
        tool_call_id=str(getattr(tool_call, "id", "") or ""),
        arguments=arguments if isinstance(arguments, Mapping) else {},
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
        or ""
    )
    resource = _record_effect_resource(tool_call)
    object_id = explicit_id or (
        resource if kind in {"file_mutation", "external_state"} else "")
    system = str(
        result.get("external_system")
        or metadata_map.get("authoritative_system")
        or ("workspace" if kind == "file_mutation" else kind)
    )
    object_type = str(
        result.get("external_object_type")
        or metadata_map.get("authoritative_object_type")
        or ("workspace_file" if kind == "file_mutation" else "")
    )
    raw_query = metadata_map.get("authoritative_query")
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


__all__ = ["record_side_effect_event"]
