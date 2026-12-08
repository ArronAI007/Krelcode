"""估算偏差可观测、可校准，以及块摘要的预算记账（Wave C / US3）。"""

from __future__ import annotations

import asyncio
import json

from krelcode.agent.context.compression import ContextManager
from krelcode.agent.context.context_usage import (
    RATIO_FLOOR_DEFAULT,
    RATIO_FLOOR_TIGHT,
    SEVERE_UNDERESTIMATE,
    EstimateDeviation,
    derive_deviation,
)
from krelcode.agent.context.summary_chunking import (
    MAX_CHUNKS,
    SummarySurface,
    bind_usage_sink,
    plan_chunks,
    summary_usage_tokens,
)
from krelcode.agent.turn.assemble.context_turn import ContextTurnCoordinator
from krelcode.core.messages import Message
from krelcode.llm.providers.mock import MockProvider


class _Snapshot:
    def __init__(self, estimated: int) -> None:
        self.estimated_input_tokens = estimated


class _Host:
    def __init__(self, estimated: int) -> None:
        self.last_context_snapshot = _Snapshot(estimated)
        self.budget_ledger: object = None


class _Ledger:
    def __init__(self) -> None:
        self.usage: list[dict[str, int]] = []

    def record_llm_usage(self, usage: dict[str, int]) -> None:
        self.usage.append(dict(usage))


def _coordinator(estimated: int) -> tuple[ContextTurnCoordinator, _Host]:
    host = _Host(estimated)
    coordinator = object.__new__(ContextTurnCoordinator)
    setattr(coordinator, "host", host)  # 只测 record_usage 的偏差逻辑
    coordinator.usage_ratio = 1.0
    coordinator.underestimate_streak = 0
    coordinator.last_estimate_deviation = None
    coordinator._estimate_warning = None
    return coordinator, host


def test_snapshot_exposes_estimated_and_actual() -> None:
    coordinator, _ = _coordinator(1_000)
    coordinator.record_usage({"input_tokens": 1_200})
    deviation = coordinator.last_estimate_deviation
    assert deviation is not None
    assert (deviation.estimated, deviation.actual) == (1_000, 1_200)
    assert abs(deviation.ratio - 1.2) < 1e-9
    assert deviation.state == "ok"


def test_underestimate_lowers_calibration_floor() -> None:
    coordinator, _ = _coordinator(10_000)
    coordinator.record_usage({"input_tokens": 5_000})
    deviation = coordinator.last_estimate_deviation
    assert deviation is not None and deviation.state == "underestimated"
    assert coordinator.usage_ratio == RATIO_FLOOR_TIGHT, "严重低估要收紧安全边际"


def test_repeated_underestimate_warns() -> None:
    coordinator, _ = _coordinator(10_000)
    for _ in range(3):
        coordinator.record_usage({"input_tokens": 8_500})
    warning = coordinator.take_estimate_warning()
    assert warning is not None and "偏低" in warning
    assert coordinator.take_estimate_warning() is None, "告警不得重复"


def test_single_ok_ratio_keeps_default_floor() -> None:
    coordinator, _ = _coordinator(10_000)
    coordinator.record_usage({"input_tokens": 10_500})
    assert coordinator.usage_ratio == min(2.0, 1.05)
    assert coordinator.take_estimate_warning() is None


def test_derive_deviation_states() -> None:
    deviation, streak, floor = derive_deviation(1_000, 600, streak=0)
    assert deviation is not None and deviation.underestimated
    assert streak == 1 and floor == RATIO_FLOOR_TIGHT
    deviation, streak, floor = derive_deviation(1_000, 2_000, streak=2)
    assert deviation is not None and deviation.state == "overestimated"
    assert streak == 0 and floor == RATIO_FLOOR_DEFAULT
    deviation, streak, floor = derive_deviation(1_000, 700, streak=0)
    assert deviation is not None
    assert deviation.ratio < SEVERE_UNDERESTIMATE
    assert floor == RATIO_FLOOR_TIGHT, "单次严重低估也要收紧安全边际"
    assert EstimateDeviation(1_000, 800, 0.8, "underestimated").underestimated


def test_chunk_summary_usage_hits_ledger() -> None:
    history = [
        Message.user(f"m{index} " + "x" * 2_000) for index in range(60)
    ]
    surface = SummarySurface(
        llm=MockProvider(fallback="digest"),
        contract=_contract(),
    )
    ledger = _Ledger()
    bind_usage_sink(surface, ledger)
    plan = plan_chunks(history, budget_tokens=4_000)
    assert len(plan.chunks) > 1

    asyncio.run(plan.render(_summarize_with(surface)))
    assert ledger.usage, "块摘要的使用量必须记进账本（FR-009）"
    assert summary_usage_tokens(surface) > 0


def test_bound_summary_usage_accumulates() -> None:
    surface = SummarySurface(
        llm=MockProvider(fallback="digest"), contract=_contract())
    ledger = _Ledger()
    bind_usage_sink(surface, ledger)
    surface.on_usage({"input_tokens": 30, "output_tokens": 10})
    assert summary_usage_tokens(surface) == 40
    assert ledger.usage == [{"input_tokens": 30, "output_tokens": 10}]


def test_manager_chunk_count_is_exposed_for_cap() -> None:
    payload = {
        "goal": "g", "completed": [], "decisions": [], "files": [],
        "tests": [], "open_issues": [], "next_steps": [],
        "critical_constraints": [],
    }
    manager = ContextManager(
        MockProvider(fallback=json.dumps(payload)),
        max_tokens=1_000,
        keep_recent=4,
        summary_input_tokens=4_000,
    )
    history = [Message.user("q " + "z" * 2_000) for _ in range(40)]
    assert asyncio.run(manager.maybe_compress(history, force=True))
    result = manager.last_compact_result
    assert result is not None and result.coverage is not None
    assert result.coverage.chunks <= MAX_CHUNKS
    assert result.coverage.omitted == 0


def _summarize_with(surface: SummarySurface):
    async def summarize(rendered: str) -> str:
        surface.on_usage({"input_tokens": 100, "output_tokens": 20})
        return "digest"
    return summarize


def _contract():
    from krelcode.agent.prompt.prompt_surface_contract import (
        COMPACT_SURFACE_CONTRACT,
    )
    return COMPACT_SURFACE_CONTRACT


def test_background_scheduler_binds_late_ledger() -> None:
    """账本每轮重建：scheduler 必须用 getter 晚绑定，而不是持有旧实例。"""
    from krelcode.agent.context.compact_scheduler import BackgroundCompactScheduler

    ledger = _Ledger()
    holder: dict[str, object] = {"ledger": None}
    history = [Message.user("q")]
    scheduler = BackgroundCompactScheduler(
        history,
        _StubManager(),
        history_provider=lambda: history,
        ledger_provider=lambda: holder["ledger"],
    )
    holder["ledger"] = ledger
    scheduler._bind_summary_usage()
    surface = scheduler.manager.summary_surface
    surface.on_usage({"input_tokens": 7, "output_tokens": 3})
    assert ledger.usage == [{"input_tokens": 7, "output_tokens": 3}]


class _StubManager:
    def __init__(self) -> None:
        self.summary_surface = SummarySurface(
            llm=MockProvider(), contract=_contract())

    @property
    def high_watermark_tokens(self) -> int:
        return 1_000

    @property
    def last_compact_result(self) -> object:
        return None

    async def maybe_compress(self, history, **kwargs):
        return False
