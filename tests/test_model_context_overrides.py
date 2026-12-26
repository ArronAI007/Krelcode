"""Per-model context budgets are applied on startup and /model switch."""

from __future__ import annotations

from types import SimpleNamespace

from krelcode.scheduling.bootstrap.composition.model_switcher import _apply_context_model_overrides


def test_hot_switch_applies_per_model_budget() -> None:
    manager = SimpleNamespace(
        keep_recent=10, keep_recent_tokens=4000, max_tokens=100000)
    loop = SimpleNamespace(
        services=SimpleNamespace(
            context=SimpleNamespace(manager=manager)))
    provider = SimpleNamespace(name="openai", model="gpt-4o")
    config = {
        "context": {
            "recent_window_messages": 10,
            "recent_window_tokens": 4000,
            "model_overrides": {
                "openai/gpt-4o": {
                    "recent_window_messages": 4,
                    "recent_window_tokens": 8000,
                    "max_tokens": 32000,
                },
            },
        },
    }

    _apply_context_model_overrides(loop, config, provider)

    assert manager.keep_recent == 4
    assert manager.keep_recent_tokens == 8000
    assert manager.max_tokens == 32000
