"""Cross-turn no-progress detection combines multiple pressure signals."""

from __future__ import annotations

from krelcode.contracts.task_progress import (
    TaskNoProgressDetector,
    TaskNoProgressPolicy,
    TurnProgressSample,
)


def test_no_progress_requires_facts_stall_plus_cost_tool_or_retry_pressure() -> None:
    detector = TaskNoProgressDetector(TaskNoProgressPolicy(
        window_turns=4,
        no_fact_turn_threshold=3,
        repeated_tool_threshold=2,
        retry_threshold=3,
        minimum_cost_slope_usd_per_turn=0.05,
    ))
    samples = (
        TurnProgressSample(
            "turn-1",
            cumulative_cost_usd=0.10,
            new_fact_count=1,
            tool_signatures=("read:src/a.py",),
        ),
        TurnProgressSample(
            "turn-2",
            cumulative_cost_usd=0.18,
            new_fact_count=0,
            tool_signatures=("read:src/a.py",),
        ),
        TurnProgressSample(
            "turn-3",
            cumulative_cost_usd=0.29,
            retry_count=2,
            new_fact_count=0,
            tool_signatures=("read:src/a.py",),
        ),
        TurnProgressSample(
            "turn-4",
            cumulative_cost_usd=0.44,
            retry_count=3,
            new_fact_count=0,
            tool_signatures=("read:src/a.py",),
        ),
    )
    decision = detector.inspect(samples)
    assert decision.stalled is True
    assert decision.action == "pause_and_checkpoint"
    assert decision.consecutive_no_fact_turns == 3
    assert decision.repeated_tool_signature == "read:src/a.py"
    assert decision.retry_count == 3
    assert decision.cost_slope_usd_per_turn > 0.05


def test_new_fact_breaks_no_progress_streak() -> None:
    detector = TaskNoProgressDetector(TaskNoProgressPolicy(
        no_fact_turn_threshold=2,
        repeated_tool_threshold=2,
        minimum_cost_slope_usd_per_turn=0.01,
    ))
    decision = detector.inspect((
        TurnProgressSample(
            "turn-1",
            cumulative_cost_usd=0.1,
            new_fact_count=0,
            tool_signatures=("search:same",),
        ),
        TurnProgressSample(
            "turn-2",
            cumulative_cost_usd=0.2,
            new_fact_count=1,
            tool_signatures=("search:same",),
        ),
        TurnProgressSample(
            "turn-3",
            cumulative_cost_usd=0.3,
            new_fact_count=1,
            tool_signatures=("search:different",),
        ),
    ))
    assert decision.stalled is False
    assert decision.consecutive_no_fact_turns == 0
