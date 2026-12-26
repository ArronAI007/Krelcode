"""微压缩的 plan/apply 分离：预览不改历史、只规划一次、计数不漂移（P0-2）。"""

from __future__ import annotations

import asyncio
import pytest

from krelcode.decision.agent.context.compression import ContextManager
from krelcode.decision.agent.context.tool_microcompact import ToolMicrocompactor
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.llm.providers.mock import MockProvider


def _history(count: int = 12, size: int = 1_200) -> list[Message]:
    history = [Message.system("SYS")]
    for index in range(count):
        history.append(Message.user(f"q{index}"))
        history.append(Message.assistant(tool_calls=[
            ToolCall(f"c{index}", "read_file", {"path": f"src/f{index}.py"})]))
        body = (f"out-{index}-" + "x" * size)[:size]
        history.append(Message.tool_result(
            f"c{index}", body, tool_name="read_file"))
    return history


def _contents(history: list[Message]) -> list[str]:
    return [message.content or "" for message in history]


def test_plan_does_not_mutate_history() -> None:
    history = _history()
    snapshot = _contents(history)
    blocks = [message.tool_blocks for message in history]
    plan = ToolMicrocompactor(keep_recent=2).plan(history)
    assert _contents(history) == snapshot, "plan 不得改动历史"
    assert [message.tool_blocks for message in history] == blocks
    assert plan.changed


def test_projected_copy_leaves_original_untouched() -> None:
    history = _history()
    snapshot = _contents(history)
    compactor = ToolMicrocompactor(keep_recent=2)
    plan = compactor.plan(history)
    projected = plan.projected(history)
    assert _contents(history) == snapshot
    assert _contents(projected) != snapshot
    for index, text in plan.texts.items():
        assert projected[index].content == text
        assert projected[index].tool_blocks is None


def test_plan_apply_matches_compact() -> None:
    reference = _history()
    planned = _history()
    expected = ToolMicrocompactor(keep_recent=2).compact(reference)
    compactor = ToolMicrocompactor(keep_recent=2)
    actual = compactor.plan(planned).apply(planned)
    assert actual.as_record() == expected.as_record()
    assert _contents(planned) == _contents(reference)


def test_plan_savings_match_recomputed_tokens() -> None:
    history = _history()
    compactor = ToolMicrocompactor(keep_recent=2)
    plan = compactor.plan(history)
    report = compactor.compact(_history())
    assert plan.before_tokens == report.before_tokens
    assert plan.after_tokens == report.after_tokens
    assert dict(plan.savings())["total"] == report.saved_tokens


def test_apply_is_idempotent() -> None:
    history = _history()
    compactor = ToolMicrocompactor(keep_recent=2)
    compactor.compact(history)
    second = compactor.compact(history)
    assert second.compacted_count == 0


def _manager(**kwargs) -> ContextManager:
    return ContextManager(MockProvider(), **kwargs)


def test_over_budget_compaction_plans_eviction_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次 maybe_compress 只规划一次驱逐（预览与提交共用同一份计划）。"""
    calls = {"plan": 0, "apply": 0}
    original_plan = ToolMicrocompactor.plan
    from krelcode.decision.agent.context.tool_microcompact import EvictionPlan

    original_apply = EvictionPlan.apply

    def counting_plan(self, *args, **kwargs):
        calls["plan"] += 1
        return original_plan(self, *args, **kwargs)

    def counting_apply(self, history):
        calls["apply"] += 1
        return original_apply(self, history)

    monkeypatch.setattr(ToolMicrocompactor, "plan", counting_plan)
    monkeypatch.setattr(EvictionPlan, "apply", counting_apply)

    history = _history(count=14, size=6_000)   # ≈21k tokens，确保超预算
    manager = _manager(max_tokens=8_000, keep_recent_tools=3)
    asyncio.run(manager.maybe_compress(history))
    assert calls["plan"] == 1, f"计划次数应为 1，实际 {calls['plan']}"
    assert calls["apply"] <= 1
    assert manager.last_microcompact_report is not None
    assert manager.last_microcompact_report.compacted_count > 0


def test_under_budget_skips_eviction_planning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预算内的每步路径完全不做驱逐规划（这是热路径）。"""
    calls = {"plan": 0}
    original_plan = ToolMicrocompactor.plan

    def counting_plan(self, *args, **kwargs):
        calls["plan"] += 1
        return original_plan(self, *args, **kwargs)

    monkeypatch.setattr(ToolMicrocompactor, "plan", counting_plan)
    manager = _manager(max_tokens=10**9, keep_recent_tools=3)
    history = _history(count=10, size=2_000)
    assert asyncio.run(manager.maybe_compress(history)) is False
    assert calls["plan"] == 0


def test_estimate_passes_are_bounded_on_over_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超预算时对历史的逐消息估算不得随"重复扫描"线性放大。"""
    import krelcode.decision.agent.context.tool_microcompact as microcompact

    counted = {"n": 0}
    original = microcompact.estimate_message_tokens

    def counting(message):
        counted["n"] += 1
        return original(message)

    monkeypatch.setattr(microcompact, "estimate_message_tokens", counting)
    history = _history(count=12, size=5_000)   # ≈15k tokens，确保超预算
    manager = _manager(max_tokens=8_000, keep_recent_tools=3)
    asyncio.run(manager.maybe_compress(history))
    # 一次 plan 需要遍历历史一次；允许少量常数项，但不得是 5~6 倍
    assert counted["n"] <= 2 * len(history) + 8, counted["n"]


def test_preview_savings_come_from_plan() -> None:
    history = _history(count=10, size=5_000)
    manager = _manager(max_tokens=20_000, keep_recent_tools=3)
    preview = manager.preview_compact(history, force=False)
    assert preview.before_tokens > preview.after_eviction_tokens
    assert dict(preview.source_savings)["tool_results"] > 0
