"""预算判断复用已测量 token：零重算、结论等价、失效正确（Wave A / US1）。"""

from __future__ import annotations

import random

import pytest

from krelcode.decision.agent.context.compression import ContextManager
from krelcode.decision.agent.context.context_plan import HistoryMetricsCache
from krelcode.core.messages import Message, ToolCall
from krelcode.core.tokens import ESTIMATE_VERSION, estimate_history_tokens
from krelcode.decision.llm.providers.mock import MockProvider


def _manager(**kwargs) -> ContextManager:
    return ContextManager(MockProvider(), **kwargs)


def _tool_history(count: int, *, chars: int = 800) -> list[Message]:
    history: list[Message] = []
    for index in range(count):
        history.append(Message.assistant(
            content=None,
            tool_calls=[ToolCall(
                id=f"c{index}", name="read_file",
                arguments={"path": f"src/m{index}.py"})],
        ))
        history.append(Message.tool_result(
            f"c{index}", "x" * chars, tool_name="read_file"))
    return history


def test_repeated_budget_check_reuses_measurement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _tool_history(12)
    manager = _manager(max_tokens=200_000)
    measured = estimate_history_tokens(history)
    calls = {"count": 0}

    import krelcode.decision.agent.context.compression as compression

    original = compression.estimate_history_tokens
    monkeypatch.setattr(
        compression, "estimate_history_tokens",
        lambda hist: (calls.__setitem__("count", calls["count"] + 1), original(hist))[1])

    for _ in range(5):
        manager.over_budget(history, history_tokens=measured)
    assert calls["count"] == 0, "复用已测量值后不得再重算整段历史"


def test_appending_one_message_estimates_only_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _tool_history(8)
    cache = HistoryMetricsCache()
    cache.measure(history)
    history.append(Message.user("再补一句"))
    before = cache.measure(history).tokens
    assert before == estimate_history_tokens(history)
    # 追加后只多了 1 条消息的 token 增量（不是整段重算）
    assert cache._total_tokens == sum(cache._token_counts)


def test_reuse_matches_full_estimate() -> None:
    manager = _manager(max_tokens=4_000)
    rng = random.Random(20261208)
    for _ in range(100):
        size = rng.randint(0, 14)
        history = [
            Message.user("q" * rng.randint(0, 400))
            if index % 2 == 0 else
            Message.assistant("a" * rng.randint(0, 400))
            for index in range(size)
        ]
        extra = rng.randint(0, 3_000)
        resume = rng.randint(0, 500)
        measured = estimate_history_tokens(history)
        assert manager.over_budget(
            history, extra_tokens=extra, output_reserve_tokens=resume,
            history_tokens=measured,
        ) == manager.over_budget(
            history, extra_tokens=extra, output_reserve_tokens=resume)


def test_reuse_at_boundary_is_identical() -> None:
    history = [Message.user("x" * 400)]
    measured = estimate_history_tokens(history)
    manager = _manager(max_tokens=measured)
    assert manager.over_budget(history, history_tokens=measured) is False
    assert manager.over_budget(history) is False
    assert manager.over_budget(
        history, extra_tokens=1, history_tokens=measured) is True
    assert manager.over_budget(history, extra_tokens=1) is True


def test_rewrite_invalidates_metric_cache() -> None:
    history = _tool_history(6)
    cache = HistoryMetricsCache()
    cache.measure(history)
    history[0] = Message.user("被替换成完全不同的内容")
    assert cache.measure(history).tokens == estimate_history_tokens(history)
    del history[3:]
    assert cache.measure(history).tokens == estimate_history_tokens(history)


def test_estimate_version_change_invalidates() -> None:
    history = _tool_history(4)
    cache = HistoryMetricsCache()
    cache.measure(history)
    cache.estimate_version = ESTIMATE_VERSION + 1
    assert cache.measure(history).tokens == estimate_history_tokens(history)
    assert cache.estimate_version == ESTIMATE_VERSION


def test_default_path_still_estimates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不传已测量值时仍按消息现算（经 meter 的逐消息缓存），结论不变。

    P0-2 之后 ``over_budget`` 的现算走 ``TokenMeter``（``MessageTokenCache``），
    所以断言落在"调用了估算器"而不是"调用了整段历史估算函数"。
    """
    history = [Message.user("hello"), Message.assistant("hi")]
    manager = _manager(max_tokens=200_000)
    import krelcode.core.tokens as tokens_module

    calls = {"count": 0}
    original = tokens_module.estimate_message_tokens

    def counting(message):
        calls["count"] += 1
        return original(message)

    monkeypatch.setattr(tokens_module, "estimate_message_tokens", counting)
    monkeypatch.setattr(
        "krelcode.decision.agent.context.compact_savings.estimate_message_tokens",
        counting, raising=False)
    assert manager.over_budget(history) is False
    assert calls["count"] >= len(history), "没有已测量值时必须真的估算"
    cached = calls["count"]
    assert manager.over_budget(history) is False
    assert calls["count"] == cached, "同一历史第二次应命中逐消息缓存"


def test_appending_one_message_estimates_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Convergence T034：追加 1 条只应触发 1 次消息估算（直接计数断言）。"""
    history = _tool_history(10)
    cache = HistoryMetricsCache()
    cache.measure(history)

    import krelcode.decision.agent.context.context_plan as context_plan

    calls = {"count": 0}
    original = context_plan.estimate_message_tokens

    def counting(message):
        calls["count"] += 1
        return original(message)

    monkeypatch.setattr(context_plan, "estimate_message_tokens", counting)
    history.append(Message.user("再补一句"))
    cache.measure(history)
    assert calls["count"] == 1


def test_message_token_cache_invalidates_on_version_change() -> None:
    """Convergence T033：单条消息缓存也必须随口径版本失效。"""
    from krelcode.core import tokens as token_module

    cache = token_module.MessageTokenCache()
    message = Message.user("一段文本")
    first = cache.tokens(message)
    cache._version = token_module.ESTIMATE_VERSION + 1
    assert cache.tokens(message) == first
    assert cache._version == token_module.ESTIMATE_VERSION
    assert cache._entries, "失效后应重新缓存"

    original = token_module.estimate_message_tokens
    token_module.estimate_message_tokens = lambda m: 999
    try:
        cache._version = token_module.ESTIMATE_VERSION + 1
        assert cache.tokens(message) == 999, "不得返回旧口径的数字"
    finally:
        token_module.estimate_message_tokens = original
