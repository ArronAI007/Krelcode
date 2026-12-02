"""Durable model-requested tool invocation records."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from enum import Enum
from types import MappingProxyType
from typing import Mapping

from .tool import SideEffectKind, ToolDescriptor, ToolExecutionRuntime
from .tool_execution import (
    ActionResultStatus,
    ActionPatchOperation,
    ActionStatePatch,
    ToolExecutionResult,
)


def _mapping(value: object) -> Mapping[str, object]:
    return MappingProxyType(
        dict(value) if isinstance(value, Mapping) else {})


class ToolInvocationStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"

    @property
    def terminal(self) -> bool:
        return self in {
            ToolInvocationStatus.SUCCEEDED,
            ToolInvocationStatus.FAILED,
            ToolInvocationStatus.CANCELLED,
        }


@dataclass(frozen=True)
class ToolInvocationRecord:
    invocation_id: str
    parent_task_id: str
    turn_id: str
    step: int
    tool_call_id: str
    tool_name: str
    arguments: Mapping[str, object]
    descriptor_version: str = ""
    descriptor_digest: str = ""
    read_only: bool = False
    replay_safe: bool = False
    side_effect_kind: str = ""
    status: ToolInvocationStatus | str = ToolInvocationStatus.PENDING
    attempt: int = 1
    result: Mapping[str, object] = field(default_factory=dict)
    error_category: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        for name in (
            "invocation_id", "parent_task_id", "turn_id", "tool_call_id",
            "tool_name", "descriptor_version", "descriptor_digest",
            "side_effect_kind", "error_category",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.invocation_id or not self.tool_call_id:
            raise ValueError(
                "ToolInvocationRecord 缺少 invocation_id/tool_call_id")
        object.__setattr__(self, "step", max(0, int(self.step)))
        object.__setattr__(
            self, "status", ToolInvocationStatus(self.status))
        object.__setattr__(
            self, "attempt", max(1, int(self.attempt)))
        object.__setattr__(self, "arguments", _mapping(self.arguments))
        object.__setattr__(self, "result", _mapping(self.result))
        object.__setattr__(self, "read_only", bool(self.read_only))
        object.__setattr__(
            self, "replay_safe", bool(self.replay_safe))
        object.__setattr__(
            self, "created_at", max(0.0, float(self.created_at)))
        object.__setattr__(
            self, "updated_at", max(0.0, float(self.updated_at)))

    def complete(
        self,
        result: ToolExecutionResult,
    ) -> "ToolInvocationRecord":
        status = (
            ToolInvocationStatus.UNKNOWN
            if ActionResultStatus(result.status).value == "unknown"
            else ToolInvocationStatus.CANCELLED
            if ActionResultStatus(result.status).value == "cancelled"
            else ToolInvocationStatus.FAILED
            if result.is_error else ToolInvocationStatus.SUCCEEDED
        )
        return replace(
            self,
            status=status,
            result=tool_execution_result_to_mapping(result),
            error_category=result.error_category,
            updated_at=time.time(),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "invocation_id": self.invocation_id,
            "parent_task_id": self.parent_task_id,
            "turn_id": self.turn_id,
            "step": self.step,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "arguments": dict(self.arguments),
            "descriptor_version": self.descriptor_version,
            "descriptor_digest": self.descriptor_digest,
            "read_only": self.read_only,
            "replay_safe": self.replay_safe,
            "side_effect_kind": self.side_effect_kind,
            "status": ToolInvocationStatus(self.status).value,
            "attempt": self.attempt,
            "result": dict(self.result),
            "error_category": self.error_category,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(
        cls,
        raw: Mapping[str, object],
    ) -> "ToolInvocationRecord":
        return cls(
            invocation_id=str(raw.get("invocation_id") or ""),
            parent_task_id=str(raw.get("parent_task_id") or ""),
            turn_id=str(raw.get("turn_id") or ""),
            step=int(str(raw.get("step") or 0)),
            tool_call_id=str(raw.get("tool_call_id") or ""),
            tool_name=str(raw.get("tool_name") or ""),
            arguments=_mapping(raw.get("arguments")),
            descriptor_version=str(
                raw.get("descriptor_version") or ""),
            descriptor_digest=str(raw.get("descriptor_digest") or ""),
            read_only=bool(raw.get("read_only", False)),
            replay_safe=bool(raw.get("replay_safe", False)),
            side_effect_kind=str(raw.get("side_effect_kind") or ""),
            status=str(raw.get("status") or "pending"),
            attempt=int(str(raw.get("attempt") or 1)),
            result=_mapping(raw.get("result")),
            error_category=str(raw.get("error_category") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            updated_at=float(str(raw.get("updated_at") or 0.0)),
        )


@dataclass(frozen=True)
class ModelToolDispatch:
    step: int
    request_id: str
    response: Mapping[str, object]
    finish_reason: str
    invocations: tuple[ToolInvocationRecord, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "step", max(0, int(self.step)))
        object.__setattr__(
            self, "request_id", str(self.request_id or "").strip())
        object.__setattr__(self, "response", _mapping(self.response))
        object.__setattr__(
            self,
            "finish_reason",
            str(self.finish_reason or "").strip(),
        )
        object.__setattr__(
            self, "invocations", tuple(self.invocations))

    @property
    def all_terminal(self) -> bool:
        return all(
            ToolInvocationStatus(item.status).terminal
            for item in self.invocations
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "step": self.step,
            "request_id": self.request_id,
            "response": dict(self.response),
            "finish_reason": self.finish_reason,
            "invocations": [
                item.to_dict() for item in self.invocations
            ],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ModelToolDispatch":
        return cls(
            step=int(str(raw.get("step") or 0)),
            request_id=str(raw.get("request_id") or ""),
            response=_mapping(raw.get("response")),
            finish_reason=str(raw.get("finish_reason") or ""),
            invocations=tool_invocations_from_raw(
                raw.get("invocations")),
        )


def tool_descriptor_digest(
    descriptor: ToolDescriptor,
    name: str,
) -> str:
    return hashlib.sha256(json.dumps({
        "name": name,
        "source": descriptor.source.value,
        "version": descriptor.version,
        "read_only": descriptor.read_only,
        "side_effect": {
            "kind": SideEffectKind(descriptor.side_effect.kind).value,
            "idempotent": descriptor.side_effect.idempotent,
            "replay_safe": descriptor.side_effect.replay_safe,
            "authoritative_system": (
                descriptor.side_effect.authoritative_system),
            "authoritative_object_type": (
                descriptor.side_effect.authoritative_object_type),
            "operation_id_argument": (
                descriptor.side_effect.operation_id_argument),
            "operation_id_result_field": (
                descriptor.side_effect.operation_id_result_field),
        },
        "implementation_digest": descriptor.implementation_digest,
        "output_schema": dict(descriptor.output_schema),
    }, ensure_ascii=False, sort_keys=True, default=str).encode(
        "utf-8")).hexdigest()


def tool_invocations_from_raw(
    raw: object,
) -> tuple[ToolInvocationRecord, ...]:
    return tuple(
        ToolInvocationRecord.from_dict(item)
        for item in raw
        if isinstance(item, Mapping)
    ) if isinstance(raw, (list, tuple)) else ()


def tool_execution_result_to_mapping(
    result: ToolExecutionResult,
) -> dict[str, object]:
    return {
        "content": result.content,
        "is_error": result.is_error,
        "data": dict(result.data),
        "runtime": ToolExecutionRuntime(result.runtime).value,
        "diagnostics": dict(result.diagnostics),
        "action_id": result.action_id,
        "status": ActionResultStatus(result.status).value,
        "raw_result_ref": result.raw_result_ref,
        "logs_ref": result.logs_ref,
        "artifact_refs": list(result.artifact_refs),
        "error_category": result.error_category,
        "retryable": result.retryable,
        "side_effect_observed": result.side_effect_observed,
        "executed_actor": result.executed_actor,
        "environment": dict(result.environment),
        "capability_version": result.capability_version,
        "started_at": result.started_at,
        "ended_at": result.ended_at,
        "cost": dict(result.cost),
        "evidence": dict(result.evidence),
        "state_patch": (
            {
                "patch_id": result.state_patch.patch_id,
                "action_id": result.state_patch.action_id,
                "operations": [
                    {
                        "kind": operation.kind,
                        "payload": dict(operation.payload),
                    }
                    for operation in result.state_patch.operations
                ],
                "base_revision": result.state_patch.base_revision,
                "metadata": dict(result.state_patch.metadata),
            }
            if result.state_patch is not None else None
        ),
        "blocks": [
            asdict(block) if is_dataclass(block) else str(block)
            for block in result.blocks
        ],
    }


def tool_execution_result_from_mapping(
    raw: Mapping[str, object],
) -> ToolExecutionResult:
    data = raw.get("data")
    diagnostics = raw.get("diagnostics")
    environment = raw.get("environment")
    cost = raw.get("cost")
    evidence = raw.get("evidence")
    artifacts = raw.get("artifact_refs")
    state_patch = _state_patch_from_mapping(raw.get("state_patch"))
    return ToolExecutionResult(
        content=str(raw.get("content") or ""),
        is_error=bool(raw.get("is_error", False)),
        data=dict(data) if isinstance(data, Mapping) else {},
        runtime=ToolExecutionRuntime(
            str(raw.get("runtime") or "local")),
        diagnostics=(
            dict(diagnostics) if isinstance(diagnostics, Mapping) else {}),
        action_id=str(raw.get("action_id") or ""),
        status=ActionResultStatus(
            str(raw.get("status") or "unknown")),
        raw_result_ref=str(raw.get("raw_result_ref") or ""),
        logs_ref=str(raw.get("logs_ref") or ""),
        artifact_refs=(
            tuple(str(item) for item in artifacts)
            if isinstance(artifacts, (list, tuple)) else ()
        ),
        error_category=str(raw.get("error_category") or ""),
        retryable=bool(raw.get("retryable", False)),
        side_effect_observed=bool(
            raw.get("side_effect_observed", False)),
        executed_actor=str(raw.get("executed_actor") or ""),
        environment=(
            dict(environment) if isinstance(environment, Mapping) else {}),
        capability_version=str(raw.get("capability_version") or ""),
        started_at=float(str(raw.get("started_at") or 0.0)),
        ended_at=float(str(raw.get("ended_at") or 0.0)),
        cost=dict(cost) if isinstance(cost, Mapping) else {},
        evidence=dict(evidence) if isinstance(evidence, Mapping) else {},
        state_patch=state_patch,
    )


def _state_patch_from_mapping(
    raw: object,
) -> ActionStatePatch | None:
    if not isinstance(raw, Mapping):
        return None
    raw_operations = raw.get("operations")
    operations = tuple(
        ActionPatchOperation(
            kind=str(item.get("kind") or ""),
            payload=_mapping(item.get("payload")),
        )
        for item in (
            raw_operations if isinstance(raw_operations, list) else ())
        if isinstance(item, Mapping)
    )
    metadata = raw.get("metadata")
    return ActionStatePatch(
        patch_id=str(raw.get("patch_id") or ""),
        action_id=str(raw.get("action_id") or ""),
        operations=operations,
        base_revision=int(str(raw.get("base_revision") or 0)),
        metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
    )


__all__ = [
    "ToolInvocationRecord",
    "ToolInvocationStatus",
    "ModelToolDispatch",
    "tool_descriptor_digest",
    "tool_execution_result_to_mapping",
    "tool_execution_result_from_mapping",
    "tool_invocations_from_raw",
]
