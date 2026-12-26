"""Slash-command and memory_search temporal entrypoints."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.contracts.tool import ToolContext
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.session.controller import SessionController
from krelcode.state.session.memory import MemoryStore
from krelcode.state.session.memory_tool import MemorySearchTool
from krelcode.execution.tools.registry import ToolRegistry


def _controller(tmp_path: Path) -> SessionController:
    loop = AgentLoop(
        llm=MockProvider(scripted=[]),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    loop.memory_store = MemoryStore(
        tmp_path, user_path=tmp_path / "global" / "entries.jsonl")
    return SessionController(loop)


def test_memory_command_validity_window_invalidate_and_as_of(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    store: MemoryStore = controller.loop.memory_store
    added = asyncio.run(controller.execute_command(
        "/memory add deploy uses make release --type project "
        "--why release gate --how run make release "
        "--topic release --valid-from 2020-01-01T00:00:00+00:00 "
        "--valid-to 2020-02-01T00:00:00+00:00"))
    assert added.handled
    assert "已写入" in added.output[0]
    entry = store.list(limit=0, include_inactive=True)[0]
    assert entry.valid_from == "2020-01-01T00:00:00+00:00"
    assert entry.valid_to == "2020-02-01T00:00:00+00:00"

    shown = asyncio.run(controller.execute_command(f"/memory show {entry.id}"))
    shown_text = "\n".join(shown.output)
    assert "validity:" in shown_text
    assert "2020-02-01T00:00:00+00:00" in shown_text

    current = asyncio.run(controller.execute_command("/memory search deploy"))
    assert "没有匹配" in current.output[0]

    historical = asyncio.run(controller.execute_command(
        "/memory search deploy --as-of 2020-01-15T00:00:00+00:00"))
    assert any("deploy uses make release" in line for line in historical.output)

    invalid = asyncio.run(controller.execute_command(
        "/memory search deploy --as-of not-a-time"))
    assert "无效 as_of" in invalid.output[0]

    invalidated = asyncio.run(controller.execute_command(
        f"/memory invalidate {entry.id} --at 2020-01-20T00:00:00+00:00 "
        "--reason superseded by new pipeline"))
    assert "已关闭有效期" in invalidated.output[0]
    updated = store.list(limit=0, include_inactive=True)[0]
    assert updated.valid_to == "2020-01-20T00:00:00+00:00"
    assert updated.metadata["invalidation_reason"] == "superseded by new pipeline"
    after = asyncio.run(controller.execute_command(
        "/memory search deploy --as-of 2020-01-25T00:00:00+00:00"))
    assert "没有匹配" in after.output[0]


def test_memory_search_tool_topic_branch_respects_as_of(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path, user_path=tmp_path / "global" / "entries.jsonl")
    entry = store.add(
        "deploy uses make release",
        topic="release",
        valid_from="2020-01-01T00:00:00+00:00",
        valid_to="2020-02-01T00:00:00+00:00",
    )
    tool = MemorySearchTool(store)
    ctx = ToolContext(workspace_root=tmp_path)
    current = asyncio.run(tool.execute({"id": entry.id}, ctx))
    assert "No relevant reviewed memory found" in current.content
    historical = asyncio.run(tool.execute(
        {"topic": "release", "as_of": "2020-01-15T00:00:00+00:00"}, ctx))
    assert not historical.is_error
    assert "deploy uses make release" in historical.content
    bad = asyncio.run(tool.execute({"query": "deploy", "as_of": "bad"}, ctx))
    assert bad.is_error
    assert "invalid as_of" in bad.content
