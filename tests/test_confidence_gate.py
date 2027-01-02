"""Confidence assessment envelope, deterministic gate, human review and fallback."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pytest

from krelcode.contracts.loop import LoopTerminationReason
from krelcode.contracts.tool import RuntimeSnapshot, SideEffectKind, ToolResult, ToolSideEffectContract
from krelcode.core.confidence import (
    ConfidenceAssessment,
    DEFAULT_CONFIDENCE_THRESHOLDS,
    assess_task_classification,
    evaluate_confidence_gate,
    validate_confidence_thresholds,
)
from krelcode.core.messages import Message, ToolCall
from krelcode.core.settings import ConfidenceGateSettings, Settings
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.replay.loop_state import AgentLoopTerminated
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def test_confidence_assessment_and_gate_policy_are_pure_and_fail_closed() -> None:
    with pytest.raises(ValueError):
        ConfidenceAssessment(node="approval", score=0.9)
    with pytest.raises(ValueError):
        ConfidenceAssessment(node="task_classification", score=1.5)
    with pytest.raises(ValueError):
        validate_confidence_thresholds({"sandbox": 0.9})
    with pytest.raises(ValueError):
        validate_confidence_thresholds({"task_classification": 2.0})
    normalized = validate_confidence_thresholds({"task_classification": 0.8})
    assert normalized == {"task_classification": 0.8}

    thresholds = {"task_classification": 0.70}
    high = ConfidenceAssessment(node="task_classification", score=0.70,
                                method="calibrated", calibrated=True)
    decision = evaluate_confidence_gate("task_classification", high, thresholds=thresholds)
    assert decision.blocked is False and decision.action == "continue"
    assert decision.score == 0.70 and decision.threshold == 0.70

    low = ConfidenceAssessment(node="task_classification", score=0.40,
                               method="calibrated", calibrated=True,
                               evidence_refs=("calibration-v1",))
    blocked = evaluate_confidence_gate("task_classification", low, thresholds=thresholds)
    assert blocked.blocked is True and blocked.action == "wait_human"
    assert "threshold" in blocked.reason
    assert blocked.allowed_resolutions == ("approve_once", "fallback", "rollback", "abort")
    assert blocked.fallback_allowed is True

    uncalibrated = ConfidenceAssessment(node="task_classification", score=0.95,
                                        method="model_self_report", calibrated=False)
    blocked_uncal = evaluate_confidence_gate(
        "task_classification", uncalibrated, thresholds=thresholds, require_calibrated=True)
    assert blocked_uncal.blocked is True and blocked_uncal.reason == "confidence is uncalibrated"
    allowed_heuristic = evaluate_confidence_gate(
        "task_classification", uncalibrated, thresholds=thresholds, require_calibrated=False)
    assert allowed_heuristic.blocked is False

    missing = evaluate_confidence_gate("task_classification", None, thresholds=thresholds,
                                       fail_closed_unknown=True)
    assert missing.blocked is True and missing.reason == "confidence missing or unknown"
    missing_ok = evaluate_confidence_gate("task_classification", None, thresholds=thresholds,
                                          fail_closed_unknown=False)
    assert missing_ok.blocked is False

    side_effect = ConfidenceAssessment(node="tool_selection", score=0.99, calibrated=True,
                                       side_effect_state="unknown")
    reconcile = evaluate_confidence_gate(
        "tool_selection", side_effect, thresholds={"tool_selection": 0.8})
    assert reconcile.blocked is True and reconcile.action == "reconcile"
    assert reconcile.fallback_allowed is False
    assert reconcile.allowed_resolutions == ("reconcile", "approve_once", "abort")

    # Control nodes never accept probabilistic thresholds or blocking.
    control = evaluate_confidence_gate("approval", high, thresholds=thresholds)
    assert control.blocked is False and "deterministic" in control.reason

    irreversible = ConfidenceAssessment.from_mapping({
        "node": "tool_arguments", "score": 0.94, "method": "calibrated",
        "calibrated": True, "reversibility": "irreversible",
    })
    irreversible_low = evaluate_confidence_gate(
        "tool_arguments", irreversible, thresholds={"tool_arguments": 0.85},
        irreversible_threshold=0.95)
    assert irreversible_low.blocked is True
    assert irreversible_low.threshold == 0.95
    assert "irreversible" in irreversible_low.reason
    irreversible_high = ConfidenceAssessment(
        node="tool_arguments", score=0.96, method="calibrated",
        calibrated=True, reversibility="irreversible")
    assert evaluate_confidence_gate(
        "tool_arguments", irreversible_high, thresholds={"tool_arguments": 0.85},
        irreversible_threshold=0.95).blocked is False
    assert evaluate_confidence_gate(
        "tool_arguments", ConfidenceAssessment(
            node="tool_arguments", score=0.94, method="calibrated",
            calibrated=True, reversibility="irreversible"),
        thresholds={"tool_arguments": 0.85}, irreversible_threshold=0.98).blocked is True
    compensable = ConfidenceAssessment.from_mapping({
        "node": "tool_arguments", "score": 0.86, "calibrated": True,
        "reversibility": "compensable",
    })
    assert evaluate_confidence_gate(
        "tool_arguments", compensable, thresholds={"tool_arguments": 0.85},
        irreversible_threshold=0.95).blocked is False
    assert ConfidenceAssessment.from_mapping({
        "node": "tool_selection", "score": 0.5, "irreversible": True,
    }).reversibility == "irreversible"

    heuristic = assess_task_classification("medium", task_type="bug_fix")
    assert heuristic.node == "task_classification"
    assert heuristic.score == 0.65 and heuristic.calibrated is False
    assert heuristic.subject_id == "bug_fix"


def test_confidence_gate_settings_defaults_and_validation() -> None:
    default = Settings.from_config({})
    assert default.confidence_gate.enabled is True
    assert default.confidence_gate.require_calibrated is False
    assert default.confidence_gate.fail_closed_unknown is True
    assert default.confidence_gate.max_fallbacks == 1
    assert default.confidence_gate.irreversible_threshold == 0.95
    assert dict(default.confidence_gate.thresholds) == dict(DEFAULT_CONFIDENCE_THRESHOLDS)

    configured = Settings.from_config({
        "confidence_gate": {
            "enabled": True, "require_calibrated": False,
            "fail_closed_unknown": False, "max_fallbacks": 9,
            "irreversible_threshold": 0.98,
            "thresholds": {
                "task_classification": 0.85,
                "tool_selection": "not-a-number",
                "approval": 0.1,
                "unknown_node": 0.5,
            },
        },
    })
    gate = configured.confidence_gate
    assert gate.enabled is True and gate.require_calibrated is False
    assert gate.fail_closed_unknown is False and gate.max_fallbacks == 5
    assert gate.irreversible_threshold == 0.98
    assert gate.thresholds["task_classification"] == 0.85
    assert gate.thresholds["tool_selection"] == DEFAULT_CONFIDENCE_THRESHOLDS["tool_selection"]
    assert "approval" not in gate.thresholds and "unknown_node" not in gate.thresholds
    assert not configured.clean
    issue_keys = {issue.key for issue in configured.issues}
    assert "thresholds.approval" in issue_keys
    assert "thresholds.unknown_node" in issue_keys
    assert "thresholds.tool_selection" in issue_keys


class _InspectTool:
    name = "inspect"
    description = "inspect context"
    parameters = {"type": "object", "properties": {}}
    read_only = True

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, args, ctx) -> ToolResult:
        self.calls += 1
        return ToolResult(content="inspected")


def _loop(tmp_path: Path, provider: MockProvider, tool: _InspectTool | None = None,
          port: object | None = None) -> AgentLoop:
    return AgentLoop(
        llm=provider,
        registry=ToolRegistry([tool or _InspectTool()]),
        tool_context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False,
                                 runtime=RuntimeSnapshot()),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
        user_input_port=port,  # type: ignore[arg-type]
    )


@dataclass
class _Exchange:
    answer: Optional[str]
    request_id: str = "confidence-request"

    async def wait(self) -> Optional[str]:
        return self.answer

    def cancel(self) -> None:
        return None


class _InputPort:
    def __init__(self, *answers: Optional[str]) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.options: list[tuple[str, ...]] = []

    def submit(self, prompt: str, options: tuple[str, ...] = (), *,
               allow_free_text: bool = True, request_id: str = ""):
        del allow_free_text, request_id
        self.prompts.append(prompt)
        self.options.append(tuple(options))
        answer = self.answers.pop(0) if self.answers else None
        return _Exchange(answer)


def _gate_config(**kwargs: object) -> ConfidenceGateSettings:
    defaults: dict[str, object] = {
        "enabled": True, "require_calibrated": False, "fail_closed_unknown": True,
        "max_fallbacks": 0,
    }
    defaults.update(kwargs)
    return ConfidenceGateSettings(**defaults)  # type: ignore[arg-type]


def test_low_confidence_task_classification_blocks_before_model(tmp_path: Path) -> None:
    provider = MockProvider(scripted=["should-not-run"])
    loop = _loop(tmp_path, provider)
    loop.confidence_gate_config = _gate_config(thresholds={"task_classification": 0.95})
    events: list[object] = []
    loop.bus.subscribe(events.append)
    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("hello there"))
    assert caught.value.termination.reason is LoopTerminationReason.REVIEW_REQUIRED
    assert "confidence gate blocked task_classification" in caught.value.termination.error
    assert provider.calls == []
    assert any(obs.kind == "confidence.gate" for obs in loop.observations)
    assert any(getattr(event, "state", "") == "waiting" and
               getattr(event, "wait_kind", "") == "review" for event in events)
    assert any(getattr(event, "state", "") == "failed" for event in events)


def test_low_confidence_model_response_blocks_tool_execution(tmp_path: Path) -> None:
    tool = _InspectTool()
    provider = MockProvider(scripted=[Message.assistant(tool_calls=[ToolCall("c1", "inspect", {})])])
    loop = _loop(tmp_path, provider, tool=tool)
    loop.confidence_gate_config = _gate_config(thresholds={"model_response": 0.9})

    def assessor(node: str, context: dict[str, object]) -> Optional[dict[str, object]]:
        if node != "model_response":
            return None
        return {"node": node, "score": 0.4, "method": "calibrated", "calibrated": True,
                "metadata": {"step": context.get("step")}}

    loop.confidence_assessor = assessor
    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("inspect"))
    assert caught.value.termination.reason is LoopTerminationReason.REVIEW_REQUIRED
    assert tool.calls == 0
    assert len(provider.calls) == 1
    assert any(obs.kind == "confidence.gate" and obs.data.get("node") == "model_response"
               for obs in loop.observations)
    assert not any(msg.role == "assistant" and msg.tool_calls for msg in loop.history)
    assert loop.history and loop.history[-1].role == "assistant"


def test_human_approve_once_resumes_and_next_gate_asks_again(tmp_path: Path) -> None:
    port = _InputPort("approve_once", "approve_once")
    provider = MockProvider(scripted=["done"])
    loop = _loop(tmp_path, provider, port=port)
    loop.confidence_gate_config = _gate_config(
        thresholds={"task_classification": 0.95, "model_response": 0.9})

    def assessor(node: str, context: dict[str, object]) -> Optional[dict[str, object]]:
        if node not in {"task_classification", "model_response"}:
            return None
        return {"node": node, "score": 0.2, "method": "calibrated", "calibrated": True}

    loop.confidence_assessor = assessor
    result = asyncio.run(loop.run("fix login bug"))
    assert result == "done"
    assert len(port.prompts) == 2
    assert all("approve_once" in options for options in port.options)
    assert any("task_classification" in prompt for prompt in port.prompts)
    assert any("model_response" in prompt for prompt in port.prompts)
    resolved = [obs for obs in loop.observations
                if obs.kind == "confidence.gate" and obs.status == "ok"
                and obs.data.get("resolution") == "approve_once"]
    assert len(resolved) == 2
    assert len({obs.data.get("gate_id") for obs in resolved}) == 2


def test_bounded_fallback_and_rollback_handoff(tmp_path: Path) -> None:
    provider = MockProvider(scripted=["should-not-run"])
    loop = _loop(tmp_path, provider)
    loop.confidence_gate_config = _gate_config(
        thresholds={"task_classification": 0.95}, max_fallbacks=1)
    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("hello there"))
    assert caught.value.termination.reason is LoopTerminationReason.REVIEW_REQUIRED
    assert provider.calls == []
    fallback_notes = [msg for msg in loop.history
                      if msg.role == "user" and "[confidence gate]" in (msg.content or "")]
    assert len(fallback_notes) == 1
    resolved = [obs for obs in loop.observations
                if obs.kind == "confidence.gate" and obs.data.get("resolution") == "fallback"]
    assert len(resolved) == 1

    port = _InputPort("rollback")
    provider2 = MockProvider(scripted=["should-not-run"])
    loop2 = _loop(tmp_path, provider2, port=port)
    loop2.confidence_gate_config = _gate_config(thresholds={"task_classification": 0.95})
    rollback_calls: list[object] = []

    def rollback(decision: object, context: object) -> bool:
        rollback_calls.append((decision, context))
        return True

    loop2.confidence_gate_rollback = rollback
    with pytest.raises(AgentLoopTerminated) as rolled:
        asyncio.run(loop2.run("hello there"))
    assert rolled.value.termination.reason is LoopTerminationReason.REVIEW_REQUIRED
    assert provider2.calls == []
    assert len(rollback_calls) == 1
    decision_record, context_record = rollback_calls[0]
    assert decision_record["node"] == "task_classification"
    assert context_record["node"] == "task_classification"
    assert any(obs.kind == "confidence.gate" and obs.data.get("resolution") == "rollback"
               for obs in loop2.observations)


def test_assessor_error_fails_closed_and_calibrated_high_continues(tmp_path: Path) -> None:
    provider = MockProvider(scripted=["done"])
    loop = _loop(tmp_path, provider)
    loop.confidence_gate_config = _gate_config(thresholds={"task_classification": 0.7})

    def broken(node: str, context: dict[str, object]) -> object:
        raise RuntimeError("assessor down")

    loop.confidence_assessor = broken
    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("fix bug"))
    assert caught.value.termination.reason is LoopTerminationReason.REVIEW_REQUIRED
    assert provider.calls == []

    provider2 = MockProvider(scripted=["done"])
    loop2 = _loop(tmp_path, provider2)
    loop2.confidence_gate_config = _gate_config(
        thresholds={"task_classification": 0.7}, require_calibrated=True)

    def confident(node: str, context: dict[str, object]) -> Optional[dict[str, object]]:
        if node != "task_classification":
            return None
        return {"node": node, "score": 0.95, "method": "calibrated", "calibrated": True}

    loop2.confidence_assessor = confident
    assert asyncio.run(loop2.run("fix bug")) == "done"
    assert not any(obs.kind == "confidence.gate" for obs in loop2.observations)


def test_tool_preflight_approve_and_fallback_control_execution(tmp_path: Path) -> None:
    port = _InputPort("approve_once")
    tool = _InspectTool()
    provider = MockProvider(scripted=[
        Message.assistant(tool_calls=[ToolCall("c1", "inspect", {})]),
        "done",
    ])
    loop = _loop(tmp_path, provider, tool=tool, port=port)
    loop.confidence_gate_config = _gate_config(thresholds={"tool_selection": 0.9})

    def assessor(node: str, context: dict[str, object]) -> Optional[dict[str, object]]:
        if node != "tool_selection":
            return None
        return {"node": node, "score": 0.3, "method": "calibrated", "calibrated": True,
                "metadata": {"tool_call": context.get("tool_call")}}

    loop.confidence_assessor = assessor
    assert asyncio.run(loop.run("inspect this")) == "done"
    assert tool.calls == 1
    assert len(port.prompts) == 1 and "tool_selection" in port.prompts[0]
    assert any(obs.kind == "confidence.gate" and obs.data.get("resolution") == "approve_once"
               for obs in loop.observations)

    fallback_provider = MockProvider(scripted=[
        Message.assistant(tool_calls=[ToolCall("c2", "inspect", {})]),
        "done",
    ])
    fallback_tool = _InspectTool()
    fallback_loop = _loop(tmp_path, fallback_provider, tool=fallback_tool)
    fallback_loop.confidence_gate_config = _gate_config(
        thresholds={"tool_selection": 0.9}, max_fallbacks=1)
    fallback_loop.confidence_assessor = assessor
    assert asyncio.run(fallback_loop.run("inspect this")) == "done"
    assert fallback_tool.calls == 0
    assert len(fallback_provider.calls) == 2
    assert any(msg.role == "user" and "[confidence gate]" in (msg.content or "")
               for msg in fallback_loop.history)
    assert any(obs.kind == "confidence.gate" and obs.data.get("resolution") == "fallback"
               for obs in fallback_loop.observations)


class _ProcessTool:
    name = "run_effect"
    description = "process side effect"
    parameters = {"type": "object", "properties": {}}
    read_only = False
    side_effect_contract = ToolSideEffectContract(
        kind=SideEffectKind.PROCESS, replay_safe=False, idempotent=False,
        compensation="stop process if possible",
        compensation_tool="request_human_compensation",
        compensation_idempotent=True)

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, args, ctx) -> ToolResult:
        self.calls += 1
        return ToolResult(content="effected")


def test_irreversible_tool_operation_uses_095_threshold(tmp_path: Path) -> None:
    tool = _ProcessTool()
    provider = MockProvider(scripted=[
        Message.assistant(tool_calls=[ToolCall("c-ir", "run_effect", {})]),
        "done",
    ])
    loop = AgentLoop(
        llm=provider,
        registry=ToolRegistry([tool]),
        tool_context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False,
                                 runtime=RuntimeSnapshot()),
        policy=AllowAllPolicy(), system_prompt="SYS")
    loop.confidence_gate_config = ConfidenceGateSettings(
        enabled=True, require_calibrated=False, fail_closed_unknown=True,
        max_fallbacks=0, irreversible_threshold=0.95,
        thresholds={"tool_selection": 0.80, "tool_arguments": 0.85})

    def assessor(node: str, context: dict[str, object]) -> Optional[dict[str, object]]:
        if node != "tool_arguments":
            return None
        assert context["tool_call"]["name"] == "run_effect"
        return {"node": node, "score": 0.94, "method": "calibrated", "calibrated": True}

    loop.confidence_assessor = assessor
    with pytest.raises(AgentLoopTerminated) as caught:
        asyncio.run(loop.run("run irreversible effect"))
    assert caught.value.termination.reason is LoopTerminationReason.REVIEW_REQUIRED
    assert tool.calls == 0
    gate_obs = [obs for obs in loop.observations if obs.kind == "confidence.gate"]
    assert gate_obs
    assert gate_obs[0].data["node"] == "tool_arguments"
    assert gate_obs[0].data["threshold"] == 0.95
    assert gate_obs[0].data["assessment"]["reversibility"] == "irreversible"
    assert "irreversible" in gate_obs[0].data["reason"]
