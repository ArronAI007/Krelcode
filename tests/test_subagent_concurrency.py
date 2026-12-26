"""Global subagent concurrency slots and waiting lifecycle."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.core.messages import Message
from krelcode.decision.llm.base import ProviderCapabilities, StreamFinished
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.scheduling.subagent.manager import SubagentManager
from krelcode.execution.safety.tool_context import ToolContext


class BlockingProvider:
    name = "blocking"
    model = "blocking-model"
    capabilities = ProviderCapabilities()

    def __init__(self, release: asyncio.Event) -> None:
        self.release = release
        self.calls = 0

    async def stream(self, messages, tools=None):
        self.calls += 1
        await self.release.wait()
        yield StreamFinished(
            Message.assistant("done"),
            finish_reason="stop",
            usage={},
        )


def test_subagent_global_max_concurrency_blocks_second_spawn(
    tmp_path: Path,
) -> None:
    async def go() -> None:
        release = asyncio.Event()
        provider = BlockingProvider(release)
        manager = SubagentManager(
            llm=provider,
            tool_factory=lambda: [],
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            max_concurrent=1,
        )
        first = await manager.spawn("first")
        second_spawn = asyncio.create_task(manager.spawn("second"))
        await asyncio.sleep(0.02)
        assert not second_spawn.done()
        release.set()
        second = await asyncio.wait_for(second_spawn, timeout=2)
        await manager.wait(first.id, timeout=2)
        await manager.wait(second.id, timeout=2)
        assert provider.calls == 2
        await manager.shutdown()

    asyncio.run(go())


def test_inline_subagent_skips_orchestration_limiter():
    """inline 子代理随 workflow 节点运行，不向全局上限申领子代理槽。"""
    import asyncio
    from types import SimpleNamespace

    from krelcode.scheduling.runtime.orchestration.limiter import OrchestrationLimiter
    from krelcode.scheduling.subagent.manager_control import SubagentControlMixin

    class _Host(SubagentControlMixin):
        runtime_task_port = object()

        def __init__(self) -> None:
            self._spawn_slots = asyncio.Semaphore(1)
            self.orchestration_limiter = OrchestrationLimiter(
                total=1, task_active=lambda: 1)

    async def scenario() -> None:
        host = _Host()
        inline = SimpleNamespace(
            inline=True, orchestration_slot_acquired=False,
            global_slot_acquired=False)
        await asyncio.wait_for(host._acquire_slots(inline), timeout=0.2)
        assert inline.orchestration_slot_acquired is False
        blocked = SimpleNamespace(
            inline=False, orchestration_slot_acquired=False,
            global_slot_acquired=False)
        try:
            await asyncio.wait_for(host._acquire_slots(blocked), timeout=0.2)
        except asyncio.TimeoutError:
            pass
        else:
            raise AssertionError("非 inline 子代理应被总上限挡住")

    asyncio.run(scenario())
