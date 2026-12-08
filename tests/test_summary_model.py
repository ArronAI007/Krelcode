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
from krelcode.agent.context.summary_chunking import (
    begin_compaction,
    SummaryModelState,
    SummarySurface,
)
from krelcode.core.messages import Message, ToolCall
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


# ---- Convergence T029–T032 -------------------------------------------------

def test_configured_failure_is_not_silent() -> None:
    """T029：配置写错时 source 必须区分于"未配置"，并留下原因。"""
    manager = _manager()
    settings = _settings({"context": {"compact_summary_model": "nope/m"}})
    target = apply_configured_summary_model(manager, settings, {}, manager.summary_surface.llm)
    assert target.error
    choice = summary_model_choice(manager)
    assert choice.source == "configured_failed", "不得冒充 main"
    assert choice.model == "m" and choice.reason


def test_parse_failure_retries_main_model() -> None:
    """T030：便宜模型返回非 JSON 时回退主模型重试，而不是直接降级结构化现场。"""
    payload = json.dumps(PAYLOAD)
    usage = {"input_tokens": 120, "output_tokens": 30}
    main = MockProvider(fallback=payload, usage=usage)
    cheap = MockProvider(fallback="这不是 JSON", usage=usage)
    manager = ContextManager(
        main, max_tokens=1_000, keep_recent=4, summary_input_tokens=4_000)
    use_summary_model(manager, cheap, provider="mock", model="cheap")
    history = [Message.user("q " + "z" * 2_000) for _ in range(12)]
    assert asyncio.run(manager.maybe_compress(history, force=True))
    assert main.calls, "解析失败必须回退主模型重试"
    assert manager.summary_surface.state.source == "fallback"
    assert manager.summary_surface.state.reason == "parse"
    assert manager.last_summary is not None
    assert manager.last_summary.source == "model"


def test_fallback_is_tried_once_per_compaction() -> None:
    """T031：便宜模型挂掉后，后续块直接走主模型（不每块都先失败一次）。"""
    from krelcode.agent.context.summary_chunking import (
        SummarySurface, plan_chunks, _surface_summarizer)

    calls = {"cheap": 0, "main": 0}

    class Broken(MockProvider):
        async def stream(self, *args, **kwargs):  # noqa: D102 - 测试替身
            calls["cheap"] += 1
            raise RuntimeError("invalid_api_key")
            yield  # pragma: no cover

    class Main(MockProvider):
        async def stream(self, *args, **kwargs):  # noqa: D102 - 测试替身
            calls["main"] += 1
            async for event in super().stream(*args, **kwargs):
                yield event

    surface = SummarySurface(
        llm=Broken(), contract=COMPACT_SURFACE_CONTRACT,
        fallback_llm=Main(fallback="digest"))
    history = [Message.user("q " + "z" * 2_000) for _ in range(60)]
    plan = plan_chunks(history, budget_tokens=2_000)
    assert len(plan.chunks) > 2
    asyncio.run(plan.render(_surface_summarizer(public_surface(surface))))
    # run_summary_request 自身的 attempts 重试是既有策略；这里只允许"一个块"的尝试量
    assert calls["cheap"] <= 2, "便宜模型不得被每个块反复尝试"
    assert calls["main"] >= 2, "后续块直接用主模型"
    assert len(plan.chunks) > calls["cheap"], "块数多于便宜模型的尝试次数"


def public_surface(surface):
    from krelcode.agent.context.summary_chunking import begin_compaction
    begin_compaction(surface)
    return surface


def test_summary_tokens_is_per_compaction() -> None:
    """T032：summary_tokens 是本次压缩的增量，不是进程累计。"""
    payload = json.dumps(PAYLOAD)
    usage = {"input_tokens": 120, "output_tokens": 30}
    manager = ContextManager(
        MockProvider(fallback=payload, usage=usage), max_tokens=1_000,
        keep_recent=4, summary_input_tokens=4_000)
    use_summary_model(manager, MockProvider(fallback=payload, usage=usage),
                      provider="mock", model="cheap")
    history = [Message.user("q " + "z" * 2_000) for _ in range(8)]
    assert asyncio.run(manager.maybe_compress(history, force=True))
    first = summary_model_choice(manager).tokens
    assert first > 0
    history2 = [Message.user("r " + "z" * 2_000) for _ in range(8)]
    assert asyncio.run(manager.maybe_compress(history2, force=True))
    second = summary_model_choice(manager).tokens
    assert second < first * 3, "第二次不得把第一次的消耗累加进来"


def test_evict_only_compaction_reports_zero_summary_tokens() -> None:
    """T035：只驱逐的压缩必须报 0，而不是上一次摘要的消耗。"""
    usage = {"input_tokens": 120, "output_tokens": 30}
    payload = json.dumps(PAYLOAD)
    manager = ContextManager(
        MockProvider(fallback=payload, usage=usage), max_tokens=1_000,
        keep_recent_tools=2, summary_input_tokens=4_000)
    use_summary_model(manager, MockProvider(fallback=payload, usage=usage),
                      provider="mock", model="cheap")
    history = [Message.user("q " + "z" * 2_000) for _ in range(8)]
    assert asyncio.run(manager.maybe_compress(history, force=True))
    assert summary_model_choice(manager).tokens > 0

    # 预算足够宽：驱逐即可解决，不会发生摘要调用
    manager.max_tokens = 4_000
    tools = [Message.system("SYS")]
    for index in range(10):
        tools.append(Message.assistant(tool_calls=[
            ToolCall(f"c{index}", "t", {})]))
        tools.append(Message.tool_result(
            f"c{index}", f"out-{index}-" + "x" * 5_000))
    manager.last_compact_result = None
    begin_compaction(manager.summary_surface)
    assert asyncio.run(manager.maybe_compress(tools, force=False))
    assert manager.last_compact_result is None, "这一轮不应发生摘要"
    assert summary_model_choice(manager).tokens == 0, "只驱逐的压缩不得报旧消耗"


def test_reason_is_cleared_between_compactions() -> None:
    """T036：回退原因不得跨压缩残留（否则 /context 显示没发生的回退）。"""
    surface = SummarySurface(
        llm=MockProvider(), contract=COMPACT_SURFACE_CONTRACT,
        fallback_llm=MockProvider(), state=SummaryModelState(
            provider="mock", model="cheap", source="fallback"))
    surface.state.reason = "auth"
    begin_compaction(surface)
    assert surface.state.source == "configured"
    assert surface.state.reason == "", "复位时必须清空原因"
