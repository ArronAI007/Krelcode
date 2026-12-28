"""P2 per-agent-definition concurrency and task budget quotas."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.contracts.application import (
    ApplicationRequestFactory,
    TaskBudget,
)
from krelcode.core.messages import Message
from krelcode.core.settings import Settings
from krelcode.decision.llm.base import ProviderCapabilities, StreamFinished
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.scheduling.subagent.limits import (
    AgentQuota,
    agent_quota_for,
    cap_application_budget,
)
from krelcode.scheduling.subagent.manager import SubagentManager


class _BlockingProvider:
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


def test_agent_quota_settings_parse_defaults_and_overrides() -> None:
    settings = Settings.from_config({
        "gateway": {
            "quota": {
                "agent_max_concurrent": 3,
                "agent_max_tokens_per_task": 40_000,
                "agent_max_cost_usd_per_task": 1.25,
                "agents": {
                    "reviewer": {
                        "max_concurrent": 1,
                        "max_tokens_per_task": 12_000,
                        "max_cost_usd_per_task": 0.5,
                    },
                },
            },
        },
    })
    quota = settings.gateway.quota
    assert quota.agent_max_concurrent == 3
    assert quota.agent_max_tokens_per_task == 40_000
    assert quota.agent_max_cost_usd_per_task == 1.25
    reviewer = quota.agent_limits["reviewer"]
    assert reviewer.max_concurrent == 1
    assert reviewer.max_tokens_per_task == 12_000
    assert reviewer.max_cost_usd_per_task == 0.5


def test_cap_application_budget_tightens_without_widening() -> None:
    application = ApplicationRequestFactory.from_input_source(
        "subagent",
        goal="review",
        budget=TaskBudget(max_tokens=50_000, max_cost_usd=1.0),
    )
    capped = cap_application_budget(
        application,
        AgentQuota(
            max_tokens_per_task=10_000,
            max_cost_usd_per_task=2.0,
        ),
    )
    assert capped.budget.max_tokens == 10_000
    assert capped.budget.max_cost_usd == 1.0

    wider = cap_application_budget(
        application,
        AgentQuota(max_tokens_per_task=100_000, max_cost_usd_per_task=5.0),
    )
    assert wider.budget.max_tokens == 50_000
    assert wider.budget.max_cost_usd == 1.0


def test_agent_quota_lookup_prefers_definition_override() -> None:
    default = AgentQuota(max_concurrent=4, max_tokens_per_task=100)
    quotas = {"reviewer": AgentQuota(max_concurrent=1, max_tokens_per_task=10)}
    assert agent_quota_for("reviewer", quotas, default).max_concurrent == 1
    assert agent_quota_for("coder", quotas, default).max_concurrent == 4


def test_per_agent_concurrency_blocks_same_definition_only(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        release = asyncio.Event()
        provider = _BlockingProvider(release)
        manager = SubagentManager(
            llm=provider,
            tool_factory=lambda: [],
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            max_concurrent=8,
            default_agent_quota=AgentQuota(),
            agent_quotas={
                "claude": AgentQuota(max_concurrent=1),
            },
        )
        first = await manager.spawn("first", definition="claude")
        second_spawn = asyncio.create_task(
            manager.spawn("second", definition="claude"))
        await asyncio.sleep(0.02)
        assert not second_spawn.done()

        # Another definition is not blocked by claude's per-agent slot.
        other = await asyncio.wait_for(
            manager.spawn("other", definition="general-purpose"),
            timeout=1,
        )
        assert other.definition == "general-purpose"

        release.set()
        second = await asyncio.wait_for(second_spawn, timeout=2)
        await manager.wait(first.id, timeout=2)
        await manager.wait(second.id, timeout=2)
        await manager.wait(other.id, timeout=2)
        assert provider.calls == 3
        await manager.shutdown()

    asyncio.run(scenario())


def test_per_agent_budget_caps_child_loop_and_application(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        release = asyncio.Event()
        release.set()
        provider = _BlockingProvider(release)
        manager = SubagentManager(
            llm=provider,
            tool_factory=lambda: [],
            tool_context=ToolContext(
                workspace_root=tmp_path,
                sandbox_enabled=False,
            ),
            policy=AllowAllPolicy(),
            default_agent_quota=AgentQuota(
                max_concurrent=2,
                max_tokens_per_task=2_000,
                max_cost_usd_per_task=0.75,
            ),
            agent_quotas={
                "claude": AgentQuota(
                    max_concurrent=1,
                    max_tokens_per_task=321,
                    max_cost_usd_per_task=0.25,
                ),
            },
        )
        handle = await manager.spawn("budgeted", definition="claude")
        await manager.wait(handle.id, timeout=2)
        assert handle.loop.token_budget == 321
        assert handle.application_request is not None
        assert handle.application_request.budget.max_tokens == 321
        assert handle.application_request.budget.max_cost_usd == 0.25
        await manager.shutdown()

    asyncio.run(scenario())
