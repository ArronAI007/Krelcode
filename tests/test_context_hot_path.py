"""P1 热路径：schema 估算缓存、plan digest 复用、预览不阻塞事件循环。"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from krelcode.decision.agent.context.compression import ContextManager
from krelcode.decision.agent.context.context_plan import HistoryMetricsCache, history_digest
from krelcode.decision.agent.context.context_usage import estimate_tool_schema_tokens
from krelcode.decision.agent.turn.tool.tool_pool import TurnToolPool
from krelcode.core.messages import Message, ToolCall
from krelcode.decision.llm.providers.mock import MockProvider


def _specs(count: int = 30) -> list[dict[str, object]]:
    return [{
        "name": f"tool{index}",
        "description": "x" * 200,
        "parameters": {
            "type": "object",
            "properties": {
                f"p{key}": {"type": "string", "description": "d" * 80}
                for key in range(10)
            },
        },
    } for index in range(count)]


def _history(count: int = 20, size: int = 2_000) -> list[Message]:
    history = [Message.system("SYS")]
    for index in range(count):
        history.append(Message.user(f"q{index}"))
        history.append(Message.assistant(tool_calls=[
            ToolCall(f"c{index}", "read_file", {"path": f"src/f{index}.py"})]))
        history.append(Message.tool_result(
            f"c{index}", (f"out-{index}-" + "x" * size)[:size],
            tool_name="read_file"))
    return history


def test_schema_tokens_memoized_per_spec_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一个 schema 列表对象只序列化一次（每步都在调用它）。"""
    specs = _specs()
    calls = {"n": 0}
    import krelcode.decision.agent.context.context_usage as usage

    real = usage.estimate_text_tokens

    def counting(text: str) -> int:
        calls["n"] += 1
        return real(text)

    monkeypatch.setattr(usage, "estimate_text_tokens", counting)
    first = estimate_tool_schema_tokens(specs)
    after_first = calls["n"]
    second = estimate_tool_schema_tokens(specs)
    assert first == second
    assert calls["n"] == after_first, "同一列表对象不得重复估算"


def test_schema_tokens_recomputed_for_new_list() -> None:
    """不同对象（同内容）仍要各自算一次，结果一致。"""
    a = estimate_tool_schema_tokens(_specs())
    b = estimate_tool_schema_tokens(_specs())
    assert a == b > 0


class _LazyTool:
    name = "lazy_tool"
    description = "按需加载的工具"
    parameters = {"type": "object", "properties": {}}

    async def execute(self, args, ctx):  # pragma: no cover - 测试替身
        raise AssertionError("not executed")


def test_tool_pool_caches_specs_until_revision_changes() -> None:
    from krelcode.execution.tools.registry import ToolRegistry

    registry = ToolRegistry()
    registry.register(_LazyTool())
    pool = TurnToolPool(registry, initial_tools=[])
    first = pool.tool_specs()
    assert pool.tool_specs() is first, "同一 revision 必须复用同一份列表"
    revision = pool.revision
    pool.load_tools(["lazy_tool"])
    assert pool.revision > revision
    refreshed = pool.tool_specs()
    assert refreshed is not first
    assert [spec["name"] for spec in refreshed] == ["lazy_tool"]


def test_metrics_digest_is_byte_identical_to_history_digest() -> None:
    """plan digest 换成增量缓存的前提：两者逐字节一致。"""
    history = _history()
    metrics = HistoryMetricsCache()
    assert metrics.measure(history).digest == history_digest(history)
    history.append(Message.user("再追加一条"))
    assert metrics.measure(history).digest == history_digest(history)
    history[3] = Message.user("被替换")
    assert metrics.measure(history).digest == history_digest(history)


def test_metrics_digest_is_much_cheaper_than_full_hash() -> None:
    history = _history(count=40, size=8_000)
    metrics = HistoryMetricsCache()
    metrics.measure(history)
    start = time.perf_counter()
    metrics.measure(history)
    incremental = time.perf_counter() - start
    start = time.perf_counter()
    history_digest(history)
    full = time.perf_counter() - start
    assert incremental * 5 < full, f"inc={incremental*1000:.2f}ms full={full*1000:.2f}ms"


def test_preview_runs_off_the_event_loop_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """压缩预览在事件循环之外执行（否则流式输出会停摆）。"""
    history = _history()
    manager = ContextManager(
        MockProvider(fallback=json.dumps({
            "goal": "g", "completed": [], "decisions": [], "files": [],
            "tests": [], "open_issues": [], "next_steps": [],
            "critical_constraints": []})),
        max_tokens=1_000, keep_recent=4)
    seen: dict[str, int] = {}
    original = ContextManager.preview_compact

    def tracking(self, *args, **kwargs):
        seen["thread"] = threading.get_ident()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ContextManager, "preview_compact", tracking)
    main_thread = threading.get_ident()
    asyncio.run(manager.maybe_compress(history, force=True))
    assert seen["thread"] != main_thread, "预览必须在工作线程里跑"


def test_preview_still_marks_state_after_thread_hop() -> None:
    """跨线程执行后，预览结果与状态仍然落在 manager 上。"""
    history = _history()
    manager = ContextManager(MockProvider(), max_tokens=1_000, keep_recent=4)
    asyncio.run(manager.maybe_compress(history, force=False))
    assert manager.last_compact_preview is not None
