"""Turn-loop confidence gate: deterministic pause, human review or bounded fallback.

The gate only evaluates semantic nodes with explicit confidence assessments.
Deterministic controls (approval/sandbox/egress/side-effect/acceptance) remain
authoritative and are never replaced by probabilistic confidence.
"""

from __future__ import annotations

import inspect
from dataclasses import replace
from typing import Any, Mapping, Sequence

from krelcode.contracts.loop import (
    LoopTerminationReason,
    Observation,
    WaitCondition,
    WaitKind,
)
from krelcode.core.confidence import (
    ConfidenceAssessment,
    ConfidenceGateDecision,
    assess_task_classification,
    evaluate_confidence_gate,
)
from krelcode.core.messages import Message
from krelcode.core.tool_schema import validate_tool_arguments

_APPROVE = {"approve_once", "approve", "approved", "yes", "y", "批准", "通过"}
_FALLBACK = {"fallback", "clarify", "replan", "retry", "澄清", "回退", "重新规划"}
_ROLLBACK = {"rollback", "revert", "restore", "回滚", "恢复"}
_ABORT = {"abort", "cancel", "reject", "no", "n", "取消", "中止"}


def _config_enabled(config: object | None) -> bool:
    return bool(getattr(config, "enabled", False)) if config is not None else False


def _resolve_sequence(value: object) -> list[object]:
    if isinstance(value, (Mapping, ConfidenceAssessment)):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


_REVERSIBILITY_RANK = {"": 0, "reversible": 0, "compensable": 1, "irreversible": 2}


def _stricter_reversibility(left: str, right: str) -> str:
    return left if _REVERSIBILITY_RANK.get(left, 0) >= _REVERSIBILITY_RANK.get(right, 0) else right


def _tool_reversibility(host: Any, tool_call: object | None) -> str:
    if tool_call is None:
        return ""
    name = str(getattr(tool_call, "name", "") or "")
    getter = getattr(host, "_current_tool_pool", None) or getattr(host, "current_tool_pool", None)
    if not callable(getter):
        return ""
    try:
        pool = getter()
        descriptor = pool.descriptor(name) if hasattr(pool, "descriptor") else None
    except Exception:
        return "irreversible"
    if descriptor is None:
        return ""
    contract = getattr(descriptor, "side_effect", None)
    if contract is None:
        return "reversible" if bool(getattr(descriptor, "read_only", False)) else "irreversible"
    metadata = getattr(contract, "metadata", None)
    meta = metadata if isinstance(metadata, Mapping) else {}
    declared = str(meta.get("reversibility") or "").strip().lower()
    if declared in {"reversible", "compensable", "irreversible"}:
        return declared
    if meta.get("irreversible") is True:
        return "irreversible"
    kind_raw = getattr(contract, "kind", "none")
    kind = str(getattr(kind_raw, "value", kind_raw)).strip().lower()
    if kind == "none":
        return "reversible"
    if bool(getattr(contract, "replay_safe", False)) and bool(getattr(contract, "idempotent", False)):
        return "reversible"
    if kind == "file_mutation" and str(getattr(contract, "compensation", "") or "").strip():
        return "compensable"
    return "irreversible"


async def _assess_node(
    runner: Any,
    host: Any,
    node: str,
    *,
    step: int,
    llm_turn: object | None = None,
    tool_call: object | None = None,
) -> list[ConfidenceAssessment]:
    assessor = getattr(host, "confidence_assessor", None)
    raw: object = None
    if callable(assessor):
        tool_calls: list[dict[str, object]] = []
        message = getattr(llm_turn, "message", None) if llm_turn is not None else None
        for call in list(getattr(message, "tool_calls", None) or []):
            tool_calls.append({"name": str(getattr(call, "name", "") or ""),
                               "arguments": dict(getattr(call, "arguments", {}) or {})})
        content = str(getattr(message, "content", "") or "")
        history = getattr(host, "history", ()) or ()
        tool_evidence_count = sum(
            1 for item in history
            if str(getattr(item, "role", "")) == "tool")
        plan_control = getattr(
            getattr(host, "_turn_tool_context", None),
            "plan_control", None)
        plan_nodes = tuple(getattr(plan_control, "nodes", ()) or ())
        plan_blocked = sum(
            1 for item in plan_nodes
            if str(getattr(getattr(item, "status", ""), "value", getattr(item, "status", "")))
            in {"blocked", "failed", "cancelled"})
        plan_completed = sum(
            1 for item in plan_nodes
            if str(getattr(getattr(item, "status", ""), "value", getattr(item, "status", "")))
            == "completed")
        selected_call = tool_call
        if selected_call is None and len(tool_calls) == 1 and message is not None:
            selected_call = message.tool_calls[0]
        tool_name = str(getattr(selected_call, "name", "") or "")
        arguments: dict[str, object] = {}
        arguments_valid = True
        if selected_call is not None:
            if bool(getattr(selected_call, "has_invalid_arguments", False)):
                arguments_valid = False
            else:
                try:
                    raw_args = getattr(selected_call, "arguments", {})
                    arguments = dict(raw_args) if isinstance(raw_args, Mapping) else {}
                except Exception:
                    arguments_valid = False
        pool = None
        getter = getattr(host, "_current_tool_pool", None)
        if callable(getter):
            try:
                pool = getter()
            except Exception:
                pool = None
        entry = pool.entry(tool_name) if pool is not None and tool_name else None
        known = entry is not None or (
            pool is not None and tool_name and pool.descriptor(tool_name) is not None)
        executable = bool(
            pool is not None and tool_name
            and callable(getattr(pool, "is_executable", None))
            and pool.is_executable(tool_name))
        validation_errors: list[object] = []
        if entry is not None and arguments_valid and selected_call is not None:
            try:
                validation_errors = list(validate_tool_arguments(
                    getattr(entry.tool, "parameters", {}), arguments))
            except Exception:
                validation_errors = []
        context = {
            "turn_id": str(getattr(runner, "turn_id", "") or ""),
            "step": step, "node": node, "tool_calls": tool_calls,
            "has_tool_calls": bool(tool_calls),
            "has_llm_turn": llm_turn is not None,
            "content": content,
            "finish_reason": str(getattr(llm_turn, "finish_reason", "") or "")
            if llm_turn is not None else "",
            "tool_evidence_count": tool_evidence_count,
            "plan_present": plan_control is not None and bool(plan_nodes),
            "plan_nodes": len(plan_nodes),
            "plan_completed": plan_completed,
            "plan_blocked": plan_blocked,
            "tool_call_present": selected_call is not None,
            "tool_call_count": len(tool_calls),
            "tool_name": tool_name,
            "tool_known": known,
            "tool_executable": executable,
            "arguments_valid": arguments_valid,
            "argument_count": len(arguments),
            "validation_error_count": len(validation_errors),
        }
        if selected_call is not None:
            context["tool_call"] = {
                "name": tool_name,
                "arguments": arguments,
            }
        fact_report = getattr(host, "_last_fact_grounding", None)
        verifications = tuple(
            getattr(fact_report, "verifications", ()) or ())
        context["fact_claims_total"] = len(verifications)
        context["fact_claims_missing"] = sum(
            1 for item in verifications if bool(getattr(item, "missing", False)))
        context["fact_claims_opposed"] = sum(
            1 for item in verifications if bool(getattr(item, "opposed", False)))
        context["fact_claims_high_risk_missing"] = sum(
            1 for item in verifications
            if bool(getattr(item, "blocking", False)))
        try:
            raw = assessor(node, context)
            if inspect.isawaitable(raw):
                raw = await raw
        except Exception as exc:
            raw = {"node": node, "score": None, "method": "assessor_error",
                   "calibrated": False,
                   "metadata": {"error": f"{type(exc).__name__}: {exc}"}}
    if raw is None and node == "task_classification":
        workflow = getattr(host, "_turn_workflow", None)
        classification = getattr(workflow, "classification", None)
        label = str(getattr(classification, "confidence", "low") or "low")
        task_type = getattr(getattr(workflow, "task_type", None), "value", "")
        return [assess_task_classification(label, task_type=str(task_type or ""))]
    if raw is None:
        return []
    assessments: list[ConfidenceAssessment] = []
    derived_reversibility = _tool_reversibility(host, tool_call)
    for item in _resolve_sequence(raw):
        if isinstance(item, ConfidenceAssessment):
            assessment = item
        elif isinstance(item, Mapping):
            payload = dict(item)
            payload.setdefault("node", node)
            try:
                assessment = ConfidenceAssessment.from_mapping(payload)
            except Exception as exc:
                assessment = ConfidenceAssessment(
                    node=node, score=None, method="invalid_assessment", calibrated=False,
                    metadata={"error": f"{type(exc).__name__}: {exc}"})
        else:
            continue
        if derived_reversibility:
            merged = _stricter_reversibility(assessment.reversibility, derived_reversibility)
            if merged != assessment.reversibility:
                assessment = replace(assessment, reversibility=merged)
        assessments.append(assessment)
    return assessments


async def _record(host: Any, runner: Any, observation_id: str, summary: str,
                  data: Mapping[str, object], *, status: str = "pending") -> None:
    recorder = getattr(host, "_record_observation", None)
    if not callable(recorder):
        return
    observation = Observation(
        observation_id=observation_id,
        turn_id=str(getattr(runner, "turn_id", "") or ""),
        source="system", kind="confidence.gate", status=status,
        summary=summary, data=dict(data), trust="derived",
        requires_validation=True,
        evidence_ids=(str(data.get("node") or ""),),
    )
    try:
        await recorder(observation)
    except Exception:
        return


def _append_fallback_note(host: Any, note: str) -> None:
    history = getattr(host, "history", None)
    if not isinstance(history, list):
        return
    if history and str(getattr(history[-1], "role", "")) == "assistant":
        history.pop()
    if history and str(getattr(history[-1], "role", "")) == "user":
        previous = str(getattr(history[-1], "content", "") or "")
        merged = Message.user(f"{previous}\n\n[confidence gate] {note}" if previous else f"[confidence gate] {note}")
        history[-1] = merged
    else:
        history.append(Message.user(f"[confidence gate] {note}"))


async def _fail_gate(runner: Any, reason: str) -> bool:
    host = getattr(runner, "host", None)
    history = getattr(host, "history", None)
    if isinstance(history, list) and history:
        last = history[-1]
        if str(getattr(last, "role", "")) == "assistant" and getattr(last, "tool_calls", None):
            history.pop()
    fail = getattr(runner, "_fail", None)
    if callable(fail):
        await fail(LoopTerminationReason.REVIEW_REQUIRED, reason, source="confidence_gate")
    return False


async def _handle_blocked(
    runner: Any, host: Any, decision: ConfidenceGateDecision, *, step: int,
) -> bool:
    counter = int(getattr(runner, "_confidence_gate_counter", 0) or 0) + 1
    runner._confidence_gate_counter = counter
    turn_id = str(getattr(runner, "turn_id", "") or "turn")
    gate_id = f"confidence-{turn_id}-{step}-{counter}"
    consumed = getattr(runner, "_confidence_consumed_approvals", None)
    if not isinstance(consumed, set):
        consumed = set()
        runner._confidence_consumed_approvals = consumed
    decision_record = decision.to_record()
    decision_record.update({"gate_id": gate_id, "step": step})
    await _record(host, runner, f"obs-{gate_id}", decision.reason, decision_record)
    config = getattr(host, "confidence_gate_config", None)
    max_fallbacks = max(0, int(getattr(config, "max_fallbacks", 1) or 0))
    fallback_count = int(getattr(runner, "_confidence_fallback_count", 0) or 0)
    condition = WaitCondition(
        kind=WaitKind.REVIEW, request_id=gate_id, resume_token=gate_id,
        reason=f"置信度门控阻断 {decision.node}: {decision.reason}",
        metadata=decision_record,
    )
    enter_waiting = getattr(host, "_enter_waiting", None)
    if callable(enter_waiting):
        await enter_waiting(condition)
    prompt = (
        f"步骤 {decision.node} 置信度不足（score={decision.score}, threshold={decision.threshold}）。"
        f"原因: {decision.reason}。请选择: {', '.join(decision.allowed_resolutions)}"
    )
    answer: str | None = None
    ask = getattr(host, "request_user_input", None)
    if callable(ask):
        try:
            answer = await ask(prompt, decision.allowed_resolutions, allow_free_text=False)
        except Exception:
            answer = None
    resume_waiting = getattr(host, "_resume_waiting", None)
    if callable(resume_waiting):
        try:
            await resume_waiting(gate_id)
        except Exception:
            pass
    normalized = str(answer or "").strip().lower()
    resolution = ""
    if normalized in _APPROVE:
        resolution = "approve_once"
    elif normalized in _FALLBACK:
        resolution = "fallback"
    elif normalized in _ROLLBACK:
        resolution = "rollback"
    elif normalized in _ABORT:
        resolution = "abort"
    elif not normalized:
        if decision.fallback_allowed and fallback_count < max_fallbacks:
            resolution = "fallback"
        else:
            resolution = "abort"
    else:
        resolution = "abort"
    if resolution == "approve_once" and resolution not in decision.allowed_resolutions:
        resolution = "abort"
    if resolution == "fallback" and (
            not decision.fallback_allowed or fallback_count >= max_fallbacks):
        resolution = "abort"
    if resolution == "rollback" and "rollback" not in decision.allowed_resolutions:
        resolution = "abort"
    if resolution == "approve_once":
        if gate_id in consumed:
            return await _fail_gate(runner, "confidence approval already consumed (single-use)")
        consumed.add(gate_id)
        resolved = {**decision_record, "resolution": "approve_once", "actor": "human"}
        await _record(host, runner, f"obs-{gate_id}-resolved", "confidence gate approved once",
                      resolved, status="ok")
        return True
    if resolution == "fallback":
        runner._confidence_fallback_count = fallback_count + 1
        note = (
            f"步骤 {decision.node} 置信度不足（{decision.reason}）。"
            "不要直接执行该低置信度步骤；请先向用户澄清目标或重新规划，再继续。"
        )
        _append_fallback_note(host, note)
        resolved = {**decision_record, "resolution": "fallback", "fallback_index": fallback_count + 1}
        runner._confidence_fallback_pending = True
        await _record(host, runner, f"obs-{gate_id}-resolved", "confidence gate bounded fallback",
                      resolved, status="ok")
        return False
    if resolution == "rollback":
        hook = getattr(host, "confidence_gate_rollback", None) or getattr(runner, "confidence_gate_rollback", None)
        if callable(hook):
            try:
                result = hook(decision_record, {"turn_id": turn_id, "step": step, "node": decision.node})
                if inspect.isawaitable(result):
                    result = await result
                if result is False:
                    return await _fail_gate(runner, "confidence gate rollback failed")
            except Exception as exc:
                return await _fail_gate(runner, f"confidence gate rollback failed: {type(exc).__name__}: {exc}")
        resolved = {**decision_record, "resolution": "rollback"}
        await _record(host, runner, f"obs-{gate_id}-resolved", "confidence gate rollback executed",
                      resolved, status="ok")
        return await _fail_gate(runner, f"confidence gate triggered rollback: {decision.node}: {decision.reason}")
    resolved = {**decision_record, "resolution": "abort"}
    await _record(host, runner, f"obs-{gate_id}-resolved", "confidence gate aborted", resolved, status="error")
    return await _fail_gate(
        runner, f"confidence gate blocked {decision.node}: {decision.reason} (human review required)")


async def enforce_confidence_gates(
    runner: Any,
    nodes: Sequence[str],
    *,
    step: int,
    llm_turn: object | None = None,
    tool_call: object | None = None,
) -> bool:
    """Evaluate configured semantic nodes; False means pause/fallback was taken."""
    if getattr(runner, "_confidence_fallback_pending", False):
        runner._confidence_fallback_pending = False
        return False
    host = getattr(runner, "host", None)
    if host is None:
        return True
    config = getattr(host, "confidence_gate_config", None)
    if not _config_enabled(config):
        return True
    raw_thresholds = getattr(config, "thresholds", None)
    thresholds = {str(k): float(str(v)) for k, v in raw_thresholds.items()} if isinstance(raw_thresholds, Mapping) else {}
    require_calibrated = bool(getattr(config, "require_calibrated", True))
    fail_closed_unknown = bool(getattr(config, "fail_closed_unknown", True))
    max_fallbacks = max(0, int(getattr(config, "max_fallbacks", 1) or 0))
    for node in nodes:
        if node not in thresholds:
            continue
        assessments = await _assess_node(
            runner, host, node, step=step, llm_turn=llm_turn, tool_call=tool_call)
        for assessment in assessments:
            fallback_allowed = int(getattr(runner, "_confidence_fallback_count", 0) or 0) < max_fallbacks
            decision = evaluate_confidence_gate(
                assessment.node, assessment, thresholds=thresholds,
                require_calibrated=require_calibrated,
                fail_closed_unknown=fail_closed_unknown,
                fallback_allowed=fallback_allowed,
                irreversible_threshold=float(str(getattr(config, "irreversible_threshold", 0.95))))
            if not decision.blocked:
                continue
            return await _handle_blocked(runner, host, decision, step=step)
    return True


__all__ = ["enforce_confidence_gates"]
