"""摘要分块：覆盖 100%、超限 map→reduce、失败降级可见（Wave B / US2）。"""

from __future__ import annotations

import asyncio
import json

import pytest

from krelcode.decision.agent.context.compact_render import MAX_MESSAGE_RENDER_CHARS
from krelcode.decision.agent.context.compression import ContextManager
from krelcode.decision.agent.context.summary_chunking import DEGRADED, DEGRADED_PREFIX, MAX_CHUNKS, OK, SummaryCoverage, plan_chunks
from krelcode.core.messages import Message
from krelcode.decision.llm.providers.mock import MockProvider

BUDGET = 24_000


def _history(count: int, chars: int = 2_000) -> list[Message]:
    return [
        Message.user(f"msg-{index} " + "x" * chars) if index % 2 == 0
        else Message.assistant(f"reply-{index} " + "y" * chars)
        for index in range(count)
    ]


def _echo(payload: list[str]):
    async def summarize(rendered: str) -> str:
        payload.append(rendered)
        return f"摘要块-{len(payload)}"
    return summarize


def test_large_interval_is_fully_covered() -> None:
    history = _history(120)
    plan = plan_chunks(history, budget_tokens=BUDGET)
    assert len(plan.chunks) > 1, "60k 区间必须分块"
    coverage = plan.coverage()
    assert coverage.compactable == 120
    assert coverage.covered == 120
    assert coverage.omitted == 0, "分块后不得再有省略"
    assert coverage.complete
    # 最后一块确实装不进 24k（这才是分块被触发的原因）
    assert sum(chunk.tokens for chunk in plan.chunks) > BUDGET


def test_chunk_ranges_are_contiguous() -> None:
    plan = plan_chunks(_history(120), budget_tokens=BUDGET)
    position = 0
    for chunk in plan.chunks:
        assert chunk.start == position, "块区间必须首尾相接、无洞无重叠"
        assert chunk.end > chunk.start, "每块至少一条消息"
        position = chunk.end
    assert position == 120


def test_fitting_interval_makes_no_extra_call() -> None:
    plan = plan_chunks(_history(8, chars=100), budget_tokens=BUDGET)
    assert plan.fits
    calls: list[str] = []
    text, chunks = asyncio.run(plan.render(_echo(calls)))
    assert calls == [], "装得下时不得多付模型调用"
    assert len(chunks) == 1 and chunks[0].status == OK
    assert "msg-0" in text and "reply-7" in text


def test_chunk_failure_degrades_visibly() -> None:
    plan = plan_chunks(_history(120), budget_tokens=BUDGET)

    async def summarize(rendered: str) -> str:
        if "msg-0" in rendered:
            raise RuntimeError("model down")
        return "ok"

    text, chunks = asyncio.run(plan.render(summarize))
    degraded = [chunk for chunk in chunks if chunk.status == DEGRADED]
    assert degraded, "失败块必须降级而不是消失"
    assert degraded[0].text.startswith(DEGRADED_PREFIX)
    coverage = plan.coverage(chunks)
    assert coverage.degraded == len(degraded)
    assert coverage.covered == 120 and coverage.omitted == 0
    assert "msg-0" in text, "降级块仍要进入最终摘要"


def test_chunk_count_is_capped_by_second_level_merge() -> None:
    history = _history(120)
    plan = plan_chunks(history, budget_tokens=1_000)
    assert len(plan.chunks) > MAX_CHUNKS
    calls: list[str] = []
    text, chunks = asyncio.run(plan.render(_capture(calls)))
    assert len(chunks) <= MAX_CHUNKS, "块数上限必须生效"
    position = 0
    for chunk in chunks:
        assert chunk.start == position
        position = chunk.end
    assert position == 120, "二级合并也不得丢消息"
    assert text


def _capture(calls: list[str]):
    async def summarize(rendered: str) -> str:
        calls.append(rendered)
        return "d"
    return summarize


def test_truncation_is_counted() -> None:
    long_text = "z" * (MAX_MESSAGE_RENDER_CHARS * 3)
    plan = plan_chunks([Message.user(long_text)], budget_tokens=BUDGET)
    assert plan.truncated == 1, "单条截断必须可计数"


def test_coverage_zero_value_is_not_optimistic() -> None:
    empty = SummaryCoverage(0, 0, 0, 0, 0)
    assert empty.complete and empty.as_dict()["chunks"] == 0


def test_manager_reports_full_coverage_for_oversized_interval() -> None:
    payload = {
        "goal": "覆盖全部待压缩消息",
        "completed": ["分块摘要"],
        "decisions": [],
        "files": [],
        "tests": [],
        "open_issues": [],
        "next_steps": [],
        "critical_constraints": ["不得丢最旧消息"],
    }
    provider = MockProvider(fallback=json.dumps(payload, ensure_ascii=False))
    manager = ContextManager(
        provider,
        max_tokens=1_000,
        keep_recent=4,
        summary_input_tokens=BUDGET,
    )
    history = _history(120)
    assert asyncio.run(manager.maybe_compress(history, force=True))
    result = manager.last_compact_result
    assert result is not None and result.coverage is not None
    coverage = result.coverage
    assert coverage.omitted == 0, "压缩报告不得再有省略"
    assert coverage.chunks > 1
    assert coverage.covered == coverage.compactable
    assert manager.last_summary is not None
    assert manager.last_summary.goal == "覆盖全部待压缩消息"


def test_omitted_count_is_visible_when_it_happens() -> None:
    """省略虽已被分块消灭，但计数通道必须仍然可读（不为 0 时要能看见）。"""
    coverage = SummaryCoverage(
        compactable=10, covered=7, omitted=3, truncated=1, chunks=2)
    assert not coverage.complete
    assert coverage.as_dict()["omitted"] == 3


@pytest.mark.parametrize("count,expect_single", [(4, True), (120, False)])
def test_plan_shape_depends_on_budget(
    count: int, expect_single: bool,
) -> None:
    plan = plan_chunks(_history(count), budget_tokens=BUDGET)
    assert (len(plan.chunks) == 1) is expect_single
