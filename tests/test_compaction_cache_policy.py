"""Compaction summary requests must not write provider prompt caches."""

from __future__ import annotations

import json

from krelcode.core.messages import Message
from krelcode.decision.llm.cache_policy import is_prompt_cache_suppressed, suppress_prompt_cache
from krelcode.decision.llm.providers.anthropic import AnthropicProvider


def _body_has_cache_control(provider: AnthropicProvider) -> bool:
    request = provider.prepare_request([
        Message.system("s" * 5000),
        Message.user("summarize"),
    ])
    return "cache_control" in json.dumps(json.loads(request.body))


def test_anthropic_cache_markers_can_be_suppressed_per_request() -> None:
    provider = AnthropicProvider(
        model="claude-3-5-sonnet", api_key="x", cache_min_tokens=0)

    assert _body_has_cache_control(provider) is True
    assert is_prompt_cache_suppressed() is False

    with suppress_prompt_cache():
        assert is_prompt_cache_suppressed() is True
        assert _body_has_cache_control(provider) is False

    assert is_prompt_cache_suppressed() is False
    assert _body_has_cache_control(provider) is True
