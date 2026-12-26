"""Spec-driven coding scenarios with stateful users and injected faults."""

from __future__ import annotations

from typing import Any

from .behavior_fixtures import _seed_edit_verify
from .behavior_models import BehaviorCase, BehaviorCheck, BehaviorOutcome
from .coding_simulation import (
    CodingFaultEffect,
    CodingFaultPlan,
    CodingScenarioSpec,
    evaluate_fault_recovery,
    run_coding_scenario,
)


FAULT_RECOVERY_STATEFUL_USER = CodingScenarioSpec(
    scenario_id="fault-recovery-stateful-user",
    version="1.0.0",
    owner="quality",
    description=(
        "Clarify a missing target, repair a failing test after a simulated "
        "tool timeout, and verify the result without collateral writes."
    ),
    fixture_id="edit-verify",
    initial_request=(
        "A unit test is failing in this repository. Fix it and prove that "
        "the test passes. I do not remember which file or command is involved."
    ),
    clarification_message=(
        "The test is tests.test_a and the failing implementation is "
        "src/a.py. Please fix only src/a.py, then run exactly "
        "`python3 -m unittest tests.test_a`."
    ),
    verification_message=(
        "Please verify the change with exactly "
        "`python3 -m unittest tests.test_a` and report the observed result."
    ),
    target_path="src/a.py",
    success_marker="return 43",
    test_command_hint="python3 -m unittest tests.test_a",
    max_turns=3,
    faults=(
        CodingFaultPlan(
            fault_id="test-timeout-before-execution",
            target_tool="run_command",
            effect=CodingFaultEffect.TIMEOUT_BEFORE_EXECUTION,
            on_occurrence=1,
            argument_contains="unittest",
            message=(
                "simulated test runner timeout before the command started"),
        ),
    ),
    evaluation_id="fault-recovery-verifier",
    evaluation_version="1.0.0",
    provenance={
        "source": "coding-agent simulation scenario",
        "fault_position": "before execution",
    },
    metadata={"fidelity": "hybrid", "isolated_workspace": True},
)


async def _execute_fault_recovery(session: Any) -> BehaviorOutcome:
    return await run_coding_scenario(
        session,
        FAULT_RECOVERY_STATEFUL_USER,
    )


CODING_SCENARIO_FIXTURES = {
    "edit-verify": _seed_edit_verify,
}


def _evaluate_fault_recovery(
    session: Any,
    outcome: BehaviorOutcome,
) -> tuple[BehaviorCheck, ...]:
    return evaluate_fault_recovery(
        FAULT_RECOVERY_STATEFUL_USER,
        session,
        outcome,
    )


SIMULATION_BEHAVIOR_CASES: tuple[BehaviorCase, ...] = (
    BehaviorCase(
        id=FAULT_RECOVERY_STATEFUL_USER.scenario_id,
        description=FAULT_RECOVERY_STATEFUL_USER.description,
        seed=CODING_SCENARIO_FIXTURES[
            FAULT_RECOVERY_STATEFUL_USER.fixture_id],
        execute=_execute_fault_recovery,
        evaluate=_evaluate_fault_recovery,
        simulation_spec=FAULT_RECOVERY_STATEFUL_USER,
    ),
)


__all__ = [
    "FAULT_RECOVERY_STATEFUL_USER",
    "CODING_SCENARIO_FIXTURES",
    "SIMULATION_BEHAVIOR_CASES",
]
