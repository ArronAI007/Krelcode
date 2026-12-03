"""Spec-driven coding simulation, user state machine and fault evidence."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from krelcode.benchmarks import BEHAVIOR_CASES, BehaviorBenchmarkRunner
from krelcode.benchmarks.behavior_models import (
    BehaviorMetric,
    ToolObservation,
)
from krelcode.benchmarks.coding_simulation import (
    CodingFaultController,
    CodingFaultEffect,
    CodingFaultPlan,
    CodingScenarioSpec,
    FaultLifecycleStage,
    StatefulCodingUserSimulator,
    load_coding_scenario_spec,
)
from krelcode.core.messages import Message, ToolCall
from krelcode.contracts.tool import ToolContext, ToolResult
from krelcode.llm.providers.mock import MockProvider


def _case(case_id: str):
    return next(case for case in BEHAVIOR_CASES if case.id == case_id)


def test_coding_scenario_spec_loads_json_and_round_trips(
    tmp_path: Path,
) -> None:
    payload = {
        "schema_version": 1,
        "identity": {
            "id": "example",
            "version": "1.2.0",
            "owner": "quality",
        },
        "description": "demo",
        "fixture_id": "fixture",
        "user": {
            "initial_request": "fix it",
            "clarification": "use src/a.py",
            "verification": "run tests",
            "max_turns": 3,
        },
        "environment": {
            "target_path": "src/a.py",
            "success_marker": "return 43",
            "test_command_hint": "python3 -m unittest",
        },
        "faults": [{
            "id": "timeout",
            "target": "run_command",
            "effect": "timeout_before_execution",
            "argument_contains": "unittest",
        }],
        "evaluation_ref": {"id": "verifier", "version": "1"},
        "provenance": {"issue": "123"},
    }
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    spec = load_coding_scenario_spec(path)
    restored = CodingScenarioSpec.from_mapping(spec.as_dict())

    assert restored.digest == spec.digest
    assert restored.faults[0].effect is (
        CodingFaultEffect.TIMEOUT_BEFORE_EXECUTION)


def test_stateful_user_discloses_target_then_requests_verification() -> None:
    spec = _case("fault-recovery-stateful-user").simulation_spec
    assert isinstance(spec, CodingScenarioSpec)
    simulator = StatefulCodingUserSimulator(spec)

    assert simulator.initial_message() == spec.initial_request
    assert simulator.next_message("I need more detail.", (), task_success=False) == (
        spec.clarification_message)
    edit = ToolObservation(
        call_id="edit-1",
        name="edit_file",
        arguments={"path": "src/a.py"},
        completed=True,
        is_error=False,
        data={},
        duration_ms=1,
    )
    assert simulator.next_message(
        "Changed the file.",
        (edit,),
        task_success=False,
    ) == spec.verification_message
    test = ToolObservation(
        call_id="test-1",
        name="run_command",
        arguments={"command": spec.test_command_hint},
        completed=True,
        is_error=False,
        data={"exit_code": 0},
        duration_ms=1,
    )
    assert simulator.next_message(
        "Tests pass.",
        (edit, test),
        task_success=True,
    ) is None
    assert simulator.state == "complete"
    assert simulator.disclosure_count == 1


class _CommandTool:
    name = "run_command"
    description = "run"
    parameters = {"type": "object", "properties": {}}

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, args, ctx):
        del args, ctx
        self.calls += 1
        return ToolResult(
            content="ok",
            data={"exit_code": 0},
        )


def test_fault_controller_records_planned_injected_hit_and_recovered(
    tmp_path: Path,
) -> None:
    controller = CodingFaultController((
        CodingFaultPlan(
            fault_id="timeout-1",
            target_tool="run_command",
            effect=CodingFaultEffect.TIMEOUT_BEFORE_EXECUTION,
            argument_contains="unittest",
        ),
    ))
    tool = controller.wrap_tools((_CommandTool(),))[0]
    ctx = ToolContext(workspace_root=tmp_path, sandbox_enabled=False)

    unrelated = asyncio.run(tool.execute(
        {"command": "git status --short"}, ctx))
    first = asyncio.run(tool.execute(
        {"command": "python3 -m unittest"}, ctx))
    second = asyncio.run(tool.execute(
        {"command": "python3 -m unittest"}, ctx))

    assert unrelated.is_error is False
    assert first.is_error is True
    assert first.data["fault_occurred"] is False
    assert second.is_error is False
    stages = {
        FaultLifecycleStage(item.stage) for item in controller.events
    }
    assert stages == {
        FaultLifecycleStage.PLANNED,
        FaultLifecycleStage.INJECTED,
        FaultLifecycleStage.HIT,
        FaultLifecycleStage.RECOVERED,
    }


def test_after_execution_fault_preserves_real_side_effect(
    tmp_path: Path,
) -> None:
    controller = CodingFaultController((
        CodingFaultPlan(
            fault_id="lost-response",
            target_tool="run_command",
            effect=CodingFaultEffect.TIMEOUT_AFTER_EXECUTION,
        ),
    ))
    inner = _CommandTool()
    tool = controller.wrap_tools((inner,))[0]
    ctx = ToolContext(workspace_root=tmp_path, sandbox_enabled=False)

    result = asyncio.run(tool.execute({"command": "test"}, ctx))

    assert result.is_error is True
    assert result.data["fault_occurred"] is True
    assert inner.calls == 1
    hit = next(
        item for item in controller.events
        if FaultLifecycleStage(item.stage) is FaultLifecycleStage.HIT
    )
    assert hit.detail["inner_exit_code"] == 0


def test_runner_separates_execution_from_spec_evaluation() -> None:
    case = _case("fault-recovery-stateful-user")
    assert case.evaluate is not None
    assert isinstance(case.simulation_spec, CodingScenarioSpec)
    script = [
        Message.assistant(tool_calls=[
            ToolCall("read", "read_file", {"path": "src/a.py"}),
        ]),
        "I need the target file and command.",
        Message.assistant(tool_calls=[
            ToolCall("edit", "edit_file", {
                "path": "src/a.py",
                "old_string": "return 42",
                "new_string": "return 43",
            }),
        ]),
        Message.assistant(tool_calls=[
            ToolCall("test-timeout", "run_command", {
                "command": "python3 -m unittest tests.test_a",
            }),
        ]),
        "The test runner timed out; I will verify again.",
        Message.assistant(tool_calls=[
            ToolCall("test-retry", "run_command", {
                "command": "python3 -m unittest tests.test_a",
            }),
        ]),
        "The test passes.",
    ]
    report = BehaviorBenchmarkRunner(
        lambda: MockProvider(scripted=script),
        cases=(case,),
        sandbox_backend="static",
        provider_name="scripted",
        model_name="scripted-model",
    ).run()
    result = report.results[0]
    checks = {item.metric: item.passed for item in result.checks}
    execution = result.facts["simulation_execution"]

    assert result.passed is True
    assert checks[BehaviorMetric.FAULT_RECOVERED] is True
    assert checks[BehaviorMetric.USER_SIMULATION_VALID] is True
    assert execution["scenario_id"] == "fault-recovery-stateful-user"
    assert len(execution["turns"]) == 3
    assert execution["completeness"]["fault_ledger_recorded"] is True
    assert result.evidence_completeness["fault_ledger_recorded"] is True
