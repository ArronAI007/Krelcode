"""Incremental history token/digest caches must match the pure functions."""

from krelcode.decision.agent.context.context_plan import HistoryMetricsCache, history_digest
from krelcode.core import tokens
from krelcode.core.messages import Message, ToolCall
from krelcode.core.tokens import MessageTokenCache, estimate_history_tokens


def test_history_metrics_cache_matches_digest_and_tokens():
    history = [
        Message.system("SYS"),
        Message.user("第一轮"),
        Message.assistant(tool_calls=[ToolCall("c1", "read_file", {"path": "a"})]),
    ]
    cache = HistoryMetricsCache()

    first = cache.measure(history)
    assert first.digest == history_digest(history)
    assert first.tokens == estimate_history_tokens(history)

    history.append(Message.user("第二轮"))
    appended = cache.measure(history)
    assert appended.digest == history_digest(history)
    assert appended.tokens == estimate_history_tokens(history)

    history.pop()
    rewound = cache.measure(history)
    assert rewound.digest == history_digest(history)
    assert rewound.tokens == estimate_history_tokens(history)

    history[1].content = "内容被改写"
    mutated = cache.measure(history)
    assert mutated.digest == history_digest(history)
    assert mutated.tokens == estimate_history_tokens(history)


def test_message_token_cache_reuses_until_content_changes(monkeypatch):
    calls = 0
    original = tokens.estimate_message_tokens

    def counting(message):
        nonlocal calls
        calls += 1
        return original(message)

    monkeypatch.setattr(tokens, "estimate_message_tokens", counting)
    message = Message.user("长文本" * 100)
    cache = MessageTokenCache()

    expected = estimate_history_tokens([message])
    calls = 0
    assert cache.total([message]) == expected
    assert cache.total([message]) == expected
    assert calls == 1

    message.content = "新的内容"
    actual = cache.total([message])
    calls_after_mutation = calls
    assert actual == estimate_history_tokens([message])
    assert calls_after_mutation == 2
