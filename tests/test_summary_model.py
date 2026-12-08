"""压缩摘要的模型选择、回退与预算（Wave B / US2）。"""

from __future__ import annotations

import asyncio
import json

import pytest

from krelcode.agent.context.compression import (
    MAX_SUMMARY_INPUT_TOKENS,
    ContextManager,
)
from krelcode.agent.context.summary_chunking import (
    SummaryModelState,
    SummarySurface,
    plan_chunks,
)
from krelcode.agent.context.summary_model import (
    summary_input_budget,
    summary_model_choice,
    use_summary_model,
)
from krelcode.agent.prompt.prompt_surface_contract import (
    COMPACT_SURFACE_CONTRACT,
)
from krelcode.core.messages import Message
from krelcode.core.settings import Settings
from krelcode.bootstrap.composition.context_summary_model import (
    apply_configured_summary_model,
    resolve_summary_model,
)
from krelcode.llm.providers.mock import MockProvider

PAYLOAD = {
    "goal": "g", "completed": [], "decisions": [], "files": [],
    "tests": [], "open_issues": [], "next_steps": [],
    "critical_constraints": [],
}


def _manager() -> ContextManager:
    return ContextManager(
        MockProvider(fallback=json.dumps(PAYLOAD)),
        max_tokens=1_000,
        keep_recent=4,
        summary_input_tokens=4_000,
    )


def _settings(raw: dict) -> Settings:
    return Settings.from_config(raw)


def test_configured_model_is_used_for_summary() -> None:
    manager = _manager()
    main = manager.summary_surface.llm
    cheap = MockProvider(fallback=json.dumps(PAYLOAD))
    choice = use_summary_model(
        manager, cheap, provider="mock", model="cheap-1")
    assert choice.source == "configured"
    assert manager.summary_surface.llm is cheap
    assert manager.summary_surface.fallback_llm is main
    history = [Message.user("q " + "z" * 2_000) for _ in range(12)]
    assert asyncio.run(manager.maybe_compress(history, force=True))
    assert main.calls == [], "配置了便宜模型时主模型不得被调用"
    assert cheap.calls
    assert summary_model_choice(manager).model == "cheap-1"


def test_unconfigured_uses_main_model() -> None:
    manager = _manager()
    choice = summary_model_choice(manager)
    assert choice.source == "main" and choice.model == ""
    history = [Message.user("q " + "z" * 2_000) for _ in range(12)]
    assert asyncio.run(manager.maybe_compress(history, force=True))
    assert manager.summary_surface.llm.calls


def test_fallback_is_visible() -> None:
    manager = _manager()
    main = manager.summary_surface.llm

    class Broken(MockProvider):
        async def stream(self, *args, **kwargs):  # noqa: D102 - 测试替身
            raise RuntimeError("invalid_api_key")
            yield  # pragma: no cover - 让 mypy 看到这是异步生成器

    use_summary_model(manager, Broken(), provider="mock", model="broken")
    surface = manager.summary_surface
    history = [Message.user("q " + "z" * 2_000) for _ in range(6)]
    plan = plan_chunks(history, budget_tokens=1_000)
    rendered, chunks = asyncio.run(plan.render(_summarizer(surface)))
    assert rendered, "回退后仍要产出摘要文本"
    assert surface.state.source == "fallback"
    assert surface.state.reason == "auth"
    assert main.calls, "回退必须真的用主模型"


def test_summary_budget_follows_actual_model_window() -> None:
    manager = _manager()
    use_summary_model(
        manager, MockProvider(), provider="mock", model="small",
        window_tokens=8_000)
    assert manager.summary_input_tokens == 2_000
    assert manager.summary_input_tokens <= MAX_SUMMARY_INPUT_TOKENS
    assert summary_input_budget(None) == MAX_SUMMARY_INPUT_TOKENS
    assert summary_input_budget(200_000) == MAX_SUMMARY_INPUT_TOKENS
    assert summary_input_budget(1_000) == 1_000  # 下限保护


def test_chunks_do_not_mix_models() -> None:
    manager = _manager()
    cheap = MockProvider(fallback=json.dumps(PAYLOAD))
    use_summary_model(manager, cheap, provider="mock", model="cheap-2")
    history = [Message.user("q " + "z" * 2_000) for _ in range(40)]
    assert asyncio.run(manager.maybe_compress(history, force=True))
    surface = manager.summary_surface
    assert surface.llm is cheap
    assert surface.fallback_llm.calls == []
    assert surface.state.source == "configured"


def test_resolve_summary_model_reads_config() -> None:
    settings = _settings({
        "context": {"compact_summary_model": "mock/cheap-x"},
        "providers": {"mock": {}},
    })
    target = resolve_summary_model(settings, {}, "mock")
    assert target.model == "cheap-x"
    assert target.provider_name == "mock"


def test_resolve_without_config_is_not_an_error() -> None:
    settings = _settings({"context": {}})
    target = resolve_summary_model(settings, {}, "mock")
    assert not target.usable and target.error == ""


def test_resolve_failure_is_reported_not_raised() -> None:
    settings = _settings({
        "context": {"compact_summary_model": "nope/m"},
    })
    target = resolve_summary_model(settings, {}, "mock")
    assert not target.usable
    assert target.error, "构造失败必须给出原因（不得静默）"


def test_apply_configured_summary_model_noop_when_unset() -> None:
    manager = _manager()
    target = apply_configured_summary_model(
        manager, _settings({"context": {}}), {}, manager.summary_surface.llm)
    assert not target.usable
    assert summary_model_choice(manager).source == "main"


def test_surface_state_defaults_to_main() -> None:
    surface = SummarySurface(
        llm=MockProvider(), contract=COMPACT_SURFACE_CONTRACT)
    assert isinstance(surface.state, SummaryModelState)
    assert surface.state.source == "main"
    assert surface.fallback_llm is None


@pytest.mark.parametrize("window,expected", [
    (None, MAX_SUMMARY_INPUT_TOKENS),
    (4_000, 1_000),
    (40_000, 10_000),
    (400_000, MAX_SUMMARY_INPUT_TOKENS),
])
def test_budget_matrix(window, expected) -> None:
    assert summary_input_budget(window) == expected


def _summarizer(surface: SummarySurface):
    from krelcode.agent.context.summary_chunking import _surface_summarizer

    return _surface_summarizer(surface)


def test_context_panel_exposes_summary_model() -> None:
    """`/context` 能读到"用了哪个模型、是否回退"。"""
    manager = _manager()
    use_summary_model(manager, MockProvider(), provider="mock", model="cheap-3")
    choice = summary_model_choice(manager)
    assert choice.provider == "mock" and choice.model == "cheap-3"
    assert "cheap-3" in f"{choice.provider}/{choice.model}"
