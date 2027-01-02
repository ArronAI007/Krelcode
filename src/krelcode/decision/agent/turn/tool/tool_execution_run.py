"""Authorized tool wait/execute/post-hook mechanics."""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Mapping, cast

from krelcode.contracts.governance import SecurityDecision
from krelcode.contracts.loop import WaitCondition
from krelcode.contracts.recovery import (
    SagaInstance,
    SagaStatus,
    SagaStep,
    SagaStepStatus,
)
from krelcode.contracts.recovery_actions import (
    TaskRecoveryAction,
    append_saga_log,
    new_saga,
    plan_compensation_transaction,
    update_saga_status,
    update_saga_step,
)
from krelcode.contracts.side_effects import SideEffectStatus
from krelcode.contracts.tool import (
    SideEffectKind,
    ToolContext,
    ToolDescriptor,
    ToolResult,
    TurnAbortSignal,
)
from krelcode.contracts.tool_execution import (
    ActionRequest,
    ActionResultStatus,
    ActionStatus,
    ToolExecutionResult,
    ToolIntent,
)
from pathlib import Path

from krelcode.core.durable_files import atomic_write_text
from krelcode.core.events import ErrorOccurred
from krelcode.core.hooks import HookResult
from krelcode.core.messages import ToolCall
from krelcode.decision.agent.turn.assemble.dependencies import AgentDependencies
from krelcode.decision.agent.turn.assemble.runtime_ports import ToolTurnHostPort
from krelcode.decision.agent.turn.replay.observation import tool_wait_kind
from krelcode.decision.agent.turn.tool.action_interrupt import execute_with_action_interrupt
from krelcode.decision.agent.turn.tool.action_plane import emit_action_state

L1_TOOL_MAX_ATTEMPTS = 2  # one bounded retry for transient read-only failures
L1_TOOL_RETRY_DELAY_SECONDS = 0.05
_NON_RETRYABLE_TOOLS = frozenset({
    "ask_user", "request_user_input", "spawn_agent", "wait_agent",
    "agent_send", "agent_cancel", "job_start", "job_kill",
    "update_plan", "exit_plan_mode",
})
_TRANSIENT_TOOL_ERROR_KINDS = frozenset({
    "timeout", "tool_timeout", "connection_error", "rate_limited",
})
_TRANSIENT_EXCEPTION_TYPES = frozenset({
    "TimeoutError", "ConnectionError", "OSError", "URLError",
})


def _l1_retry_allowed(
    descriptor: ToolDescriptor,
    action: ActionRequest | None,
    tool_name: str = "",
) -> bool:
    """Only explicitly pure/read-only tools may be retried at L1.

    Side-effectful, committed/unknown, approval-bound and user-interaction
    tools must return the failure to the step/loop layer instead of replaying.
    """
    if not descriptor.read_only:
        return False
    if str(tool_name or "") in _NON_RETRYABLE_TOOLS:
        return False
    contract = descriptor.side_effect
    if SideEffectKind(contract.kind) is not SideEffectKind.NONE:
        return False
    if not (contract.replay_safe and contract.idempotent):
        return False
    if action is not None and (
        action.requires_approval
        or action.approval_grant_id
        or action.approval_consumption_id
    ):
        return False
    return True


def _transient_tool_result(result: ToolExecutionResult) -> bool:
    if not result.is_error or result.side_effect_observed:
        return False
    if result.status is ActionResultStatus.UNKNOWN:
        return False
    diagnostics = result.diagnostics
    if diagnostics.get("retryable") is True:
        return True
    kind = str(diagnostics.get("error_kind") or "")
    if kind in _TRANSIENT_TOOL_ERROR_KINDS:
        return True
    if kind == "runtime_exception":
        return str(
            diagnostics.get("exception_type") or ""
        ) in _TRANSIENT_EXCEPTION_TYPES
    return False


async def _execute_l1_tool(
    host: ToolTurnHostPort,
    dependencies: AgentDependencies,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    action: ActionRequest | None,
    intent: ToolIntent,
    max_attempts: int | None = None,
) -> ToolExecutionResult:
    allowed = _l1_retry_allowed(descriptor, action, tool_call.name)
    limit = (
        max(1, int(max_attempts))
        if max_attempts is not None
        else (L1_TOOL_MAX_ATTEMPTS if allowed else 1)
    )
    attempt = 0
    while True:
        attempt += 1
        result = await execute_with_action_interrupt(
            host,
            lambda: dependencies.execution_runtime.execute(intent),
            intent,
            action_id=(action.action_id if action is not None else ""),
            source=descriptor.source.value,
        )
        if not (
            _transient_tool_result(result)
            and attempt < limit
        ):
            updated = replace(
                result,
                diagnostics={
                    **dict(result.diagnostics),
                    "l1_retry_attempts": attempt,
                    "l1_retry_limit": limit,
                    "l1_retried": attempt > 1,
                },
            )
            if updated.is_error:
                updated = replace(
                    updated,
                    diagnostics={
                        **dict(updated.diagnostics),
                        "error_layer": "l1_tool",
                    },
                )
            return updated
        await asyncio.sleep(L1_TOOL_RETRY_DELAY_SECONDS)


async def run_tool_intent(
    host: ToolTurnHostPort,
    dependencies: AgentDependencies,
    tool_call: ToolCall,
    descriptor: ToolDescriptor,
    action: ActionRequest | None,
    execution_ctx: ToolContext,
    intent: ToolIntent,
    pre_hook: HookResult,
    security_decision: SecurityDecision,
) -> ToolExecutionResult:
    wait_kind = tool_wait_kind(tool_call.name)
    if wait_kind is not None:
        await host._enter_waiting(WaitCondition(
            kind=wait_kind,
            request_id=tool_call.id,
            reason=f"{tool_call.name} 等待外部完成",
        ))
        if action is not None:
            await emit_action_state(
                host, action, ActionStatus.WAITING_RESULT)
    try:
        result = await _execute_l1_tool(
            host,
            dependencies,
            tool_call,
            descriptor,
            action,
            intent,
        )
    finally:
        if wait_kind is not None:
            await host._resume_waiting(tool_call.id)
    result = replace(
        result,
        diagnostics={
            **dict(result.diagnostics),
            "security_decision": security_decision.decision_hash,
        },
    )
    if result.diagnostics.get("error_kind") == "runtime_exception":
        await host._emit(ErrorOccurred(
            result.content.removeprefix("工具执行出错: "),
            tool_call.name,
        ))

    post_hook = await host._after_tool_hook(
        tool_call, result.to_tool_result())
    contexts = (*pre_hook.context, *post_hook.context)
    if contexts:
        blocks = "\n\n".join(
            f"<hook_context>\n{item}\n</hook_context>" for item in contexts)
        result = replace(
            result,
            content=(result.content + "\n\n" + blocks).strip(),
        )
    return result


__all__ = [
    "L1_TOOL_MAX_ATTEMPTS",
    "L1_TOOL_RETRY_DELAY_SECONDS",
    "run_tool_intent",
]

MAX_COMPENSATION_FILE_BYTES = 256 * 1024


def _resolve_workspace_path(ctx: ToolContext, raw: str) -> Path:
    if not raw or not str(raw).strip():
        raise ValueError("路径不能为空")
    root = Path(ctx.workspace_root).resolve()
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"路径越出工作区: {resolved}")
    return resolved


def capture_compensation_payload(
    loop: object,
    contract: object,
    tool_call: object,
) -> Mapping[str, object]:
    """Capture a bounded file pre-image for executable compensation."""
    metadata = getattr(contract, "metadata", None)
    if not isinstance(metadata, Mapping) or not metadata.get(
        "capture_file_pre_image",
    ):
        return {}
    ctx = getattr(loop, "_turn_tool_context", None)
    if ctx is None:
        return {}
    arguments = getattr(tool_call, "arguments", None)
    if not isinstance(arguments, Mapping):
        return {}
    field_name = str(
        getattr(contract, "operation_id_argument", "") or "path")
    raw_path = str(arguments.get(field_name) or "")
    if not raw_path:
        return {}
    try:
        path = _resolve_workspace_path(ctx, raw_path)
    except ValueError:
        return {"path": raw_path, "capture_error": "path outside workspace"}
    if not path.exists():
        return {"path": raw_path, "existed": False}
    if not path.is_file():
        return {"path": raw_path, "capture_error": "target is not a file"}
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return {
            "path": raw_path,
            "capture_error": f"read failed: {exc}",
        }
    if len(raw) > MAX_COMPENSATION_FILE_BYTES:
        return {
            "path": raw_path,
            "existed": True,
            "capture_error": "file exceeds compensation size limit",
        }
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {
            "path": raw_path,
            "existed": True,
            "capture_error": "file is not valid utf-8",
        }
    return {
        "path": raw_path,
        "existed": True,
        "content": content,
    }


def _restore_file_compensation(
    ctx: ToolContext,
    arguments: Mapping[str, object],
) -> ToolResult:
    raw_path = str(arguments.get("path") or "")
    pre_image = arguments.get("pre_image")
    if not raw_path or not isinstance(pre_image, Mapping):
        return ToolResult(
            content="restore_file 补偿缺少 path 或 pre_image",
            is_error=True,
        )
    capture_error = str(pre_image.get("capture_error") or "")
    if capture_error:
        return ToolResult(
            content=f"无法恢复 {raw_path}: {capture_error}",
            is_error=True,
        )
    try:
        path = _resolve_workspace_path(ctx, raw_path)
    except ValueError as exc:
        return ToolResult(
            content=f"恢复路径非法: {exc}",
            is_error=True,
        )
    existed = bool(pre_image.get("existed", False))
    try:
        if existed:
            content = pre_image.get("content")
            if not isinstance(content, str):
                return ToolResult(
                    content=f"无法恢复 {raw_path}: 缺少原始内容",
                    is_error=True,
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, content)
            registry = getattr(ctx.services, "file_versions", None)
            if registry is not None:
                registry.record(
                    str(path),
                    hashlib.sha256(content.encode("utf-8")).hexdigest(),
                )
        elif path.exists():
            if path.is_dir():
                return ToolResult(
                    content=f"无法删除目录 {raw_path}",
                    is_error=True,
                )
            path.unlink()
    except OSError as exc:
        return ToolResult(
            content=f"恢复 {raw_path} 失败: {exc}",
            is_error=True,
        )
    return ToolResult(content=f"已恢复 {raw_path} 到操作前状态")


async def execute_compensation_tool(
    loop: object,
    tool_name: str,
    arguments: Mapping[str, object],
) -> ToolResult:
    """Execute one compensation tool (internal restore_file or registry tool)."""
    if tool_name == "restore_file":
        ctx = getattr(loop, "_turn_tool_context", None)
        if ctx is None:
            return ToolResult(
                content="补偿缺少工具上下文",
                is_error=True,
            )
        return _restore_file_compensation(ctx, arguments)
    if tool_name == "request_human_compensation":
        return ToolResult(
            content=(
                "该副作用没有安全的自动补偿动作，已 fail-closed 并转人工介入: "
                + str(arguments.get("reason") or "manual compensation required")
            ),
            is_error=True,
        )
    services = getattr(loop, "services", None)
    prompt = getattr(services, "prompt", None)
    registry = getattr(prompt, "registry", None)
    getter = getattr(registry, "get", None)
    tool = getter(tool_name) if callable(getter) else None
    if tool is None:
        return ToolResult(
            content=f"未知补偿工具: {tool_name}",
            is_error=True,
        )
    base_ctx = getattr(loop, "_turn_tool_context", None)
    if base_ctx is None:
        return ToolResult(
            content=f"补偿工具 {tool_name} 缺少工具上下文",
            is_error=True,
        )
    ctx = replace(base_ctx, abort=TurnAbortSignal())
    try:
        return cast(ToolResult, await tool.execute(dict(arguments), ctx))
    except Exception as exc:
        return ToolResult(
            content=(
                f"补偿工具 {tool_name} 执行失败: "
                f"{type(exc).__name__}: {exc}"),
            is_error=True,
        )


@dataclass(frozen=True)
class CompensationTransactionResult:
    attempted: tuple[str, ...] = ()
    compensated: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    requires_user: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    human_intervention_required: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "attempted": list(self.attempted),
            "compensated": list(self.compensated),
            "failed": list(self.failed),
            "skipped": list(self.skipped),
            "requires_user": list(self.requires_user),
            "errors": list(self.errors),
            "human_intervention_required": (
                self.human_intervention_required),
        }


def _saga_step_status(effect_status: SideEffectStatus) -> SagaStepStatus:
    if effect_status is SideEffectStatus.COMMITTED:
        return SagaStepStatus.COMPLETED
    if effect_status is SideEffectStatus.COMPENSATED:
        return SagaStepStatus.COMPENSATED
    if effect_status is SideEffectStatus.COMPENSATION_FAILED:
        return SagaStepStatus.COMPENSATION_FAILED
    if effect_status is SideEffectStatus.NOT_APPLIED:
        return SagaStepStatus.SKIPPED
    return SagaStepStatus.FAILED


def _persist_task_saga(
    store: object | None,
    task_id: str,
    side_effects: tuple[Any, ...],
    outcome: CompensationTransactionResult,
) -> str:
    """Project task compensation facts into the durable Saga log."""
    if store is None:
        return ""
    load = getattr(store, "load", None)
    save = getattr(store, "save", None)
    if not callable(load) or not callable(save):
        return "saga store unavailable"
    saga_id = f"task-compensation-{task_id}"
    saga = load(saga_id)
    now = time.time()
    if saga is None:
        specs = [
            {
                "step_id": item.effect_id,
                "name": item.effect_id,
                "status": _saga_step_status(
                    SideEffectStatus(item.status)).value,
                "max_attempts": 1,
                "compensation_max_attempts": 1,
                "error": str(getattr(item, "error", "") or ""),
                "metadata": {
                    "kind": str(item.kind),
                },
            }
            for item in side_effects
        ]
        saga = new_saga(
            saga_id,
            specs,
            task_id=task_id,
            metadata={"source": "task_side_effects"},
            created_at=now,
        )
        saga = update_saga_status(
            saga, SagaStatus.COMPENSATING)
        saga = append_saga_log(
            saga, "saga_compensating", timestamp=now)
    else:
        saga = append_saga_log(
            saga, "saga_compensation_updated", timestamp=now)
    changed = False
    for item in side_effects:
        status = _saga_step_status(SideEffectStatus(item.status))
        current = saga.step(item.effect_id)
        if current is None:
            saga = replace(
                saga,
                steps=(*saga.steps, SagaStep(
                    step_id=item.effect_id,
                    name=item.effect_id,
                    status=status,
                    metadata={"kind": str(item.kind)},
                )),
                version=saga.version + 1,
            )
            saga = append_saga_log(
                saga,
                f"step_{status.value}",
                step_id=item.effect_id,
                timestamp=now,
            )
            changed = True
            continue
        if current.status is not status:
            saga = update_saga_step(
                saga,
                item.effect_id,
                status=status,
                compensation_attempts=(
                    current.compensation_attempts
                    + (1 if item.effect_id in outcome.attempted else 0)),
            )
            saga = append_saga_log(
                saga,
                f"step_{status.value}",
                step_id=item.effect_id,
                timestamp=now,
            )
            changed = True
    remaining = [saga.step(effect_id) for effect_id in (
        item.effect_id for item in side_effects)]
    failed = bool(outcome.failed or outcome.requires_user) or any(
        step is not None and step.status in {
            SagaStepStatus.FAILED,
            SagaStepStatus.COMPENSATION_FAILED,
            SagaStepStatus.COMPLETED,
        }
        for step in remaining
    )
    final_status = (
        SagaStatus.COMPENSATION_FAILED if failed
        else SagaStatus.COMPENSATED
    )
    if changed or saga.status is not final_status:
        saga = update_saga_status(
            saga,
            final_status,
            error="; ".join(outcome.errors),
        )
        saga = append_saga_log(
            saga,
            (
                "saga_compensation_failed"
                if failed else "saga_compensated"
            ),
            details={
                "compensated": list(outcome.compensated),
                "failed": list(outcome.failed),
                "requires_user": list(outcome.requires_user),
            },
            timestamp=now,
        )
        save(saga)
    return ""


async def run_compensation_transaction(
    task_runtime: object,
    task_id: str,
    *,
    execute: Callable[
        [str, Mapping[str, object]], Awaitable[object]
    ] | None = None,
    saga_store: object | None = None,
) -> CompensationTransactionResult:
    """Execute the opt-in reverse-order compensation plan for one task."""
    inspect = getattr(task_runtime, "inspect", None)
    if not callable(inspect):
        raise TypeError("task_runtime.inspect unavailable")
    state = inspect(task_id)
    side_effects = tuple(getattr(state, "side_effects", ()))
    decisions = plan_compensation_transaction(side_effects)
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
            update = getattr(task_runtime, "update_side_effect", None)
            if callable(update):
                try:
                    update(
                        task_id,
                        decision.effect_id,
                        SideEffectStatus.COMPENSATION_FAILED,
                        compensation=decision.tool_name,
                        evidence={
                            "compensation_tool": decision.tool_name,
                            "compensation_success": False,
                            "compensation_error": errors[-1],
                            "requires_human": True,
                            "human_intervention_required": True,
                            "source": "compensation_transaction",
                        },
                    )
                except Exception:
                    pass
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
                        "requires_human": not success,
                        "human_intervention_required": not success,
                        "compensation_idempotency_key": (
                            f"{task_id}:compensation:"
                            f"{decision.effect_id}"),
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
    human_required = bool(failed or errors or requires_user)
    outcome = CompensationTransactionResult(
        attempted=tuple(attempted),
        compensated=tuple(compensated),
        failed=tuple(failed),
        skipped=tuple(skipped),
        requires_user=tuple(requires_user),
        errors=tuple(errors),
        human_intervention_required=human_required,
    )
    final_state = inspect(task_id)
    final_effects = tuple(getattr(final_state, "side_effects", side_effects))
    try:
        saga_error = _persist_task_saga(
            saga_store, task_id, final_effects, outcome)
    except Exception as exc:
        saga_error = f"{type(exc).__name__}: {exc}"
    if saga_error:
        outcome = replace(
            outcome,
            errors=(*outcome.errors, f"saga persistence: {saga_error}"),
        )
    record_event = getattr(task_runtime, "record_event", None)
    if callable(record_event):
        if human_required:
            try:
                record_event(
                    task_id,
                    {
                        "requires_human": True,
                        "failed": list(outcome.failed),
                        "requires_user": list(outcome.requires_user),
                        "errors": list(outcome.errors),
                        "effect_ids": sorted(set(
                            (*outcome.failed, *outcome.requires_user))),
                    },
                    event_type="compensation_human_intervention_required",
                )
            except Exception:
                pass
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
    "L1_TOOL_MAX_ATTEMPTS",
    "L1_TOOL_RETRY_DELAY_SECONDS",
    "MAX_COMPENSATION_FILE_BYTES",
    "capture_compensation_payload",
    "execute_compensation_tool",
    "run_compensation_transaction",
    "run_tool_intent",
]
