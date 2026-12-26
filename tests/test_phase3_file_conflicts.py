"""Phase 3 / G4: stale whole-file writes must be rejected, not silently applied."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from krelcode.decision.agent.prompts import build_system_prompt
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.core.events import EventBus, ToolCallCompleted
from krelcode.core.messages import Message, ToolCall
from krelcode.contracts.tool import ToolContext, ToolServices
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.tools.builtin.edit_file import EditFileTool
from krelcode.execution.tools.builtin.read_file import ReadFileTool
from krelcode.execution.tools.builtin.write_file import WriteFileTool
from krelcode.execution.tools.registry import ToolRegistry
from krelcode.core.fsutils import InMemoryFileVersionRegistry


def _context(tmp_path: Path) -> ToolContext:
    return ToolContext(
        workspace_root=tmp_path,
        services=ToolServices(file_versions=InMemoryFileVersionRegistry()),
    )


def _run(tool: object, arguments: dict[str, object], context: ToolContext):
    return asyncio.run(tool.execute(arguments, context))  # type: ignore[attr-defined]


def test_write_rejects_external_modification_after_read(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("original\n", encoding="utf-8")
    context = _context(tmp_path)
    read = _run(ReadFileTool(), {"path": "note.txt"}, context)
    assert read.is_error is False

    target.write_text("user edit\n", encoding="utf-8")

    result = _run(
        WriteFileTool(),
        {"path": "note.txt", "content": "agent overwrite\n"},
        context,
    )

    assert result.is_error is True
    assert "外部修改" in result.content
    assert "重新读取" in result.content
    assert target.read_text(encoding="utf-8") == "user edit\n", "不得覆盖用户改动"


def test_write_allows_unchanged_after_read(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("original\n", encoding="utf-8")
    context = _context(tmp_path)
    _run(ReadFileTool(), {"path": "note.txt"}, context)

    result = _run(
        WriteFileTool(),
        {"path": "note.txt", "content": "agent overwrite\n"},
        context,
    )

    assert result.is_error is False
    assert target.read_text(encoding="utf-8") == "agent overwrite\n"

    # The registry records the new digest, so a second write is not stale.
    second = _run(
        WriteFileTool(),
        {"path": "note.txt", "content": "second overwrite\n"},
        context,
    )
    assert second.is_error is False


def test_write_without_read_keeps_whole_file_replacement(tmp_path: Path) -> None:
    """整文件替换仍是显式语义：没有基线时不误报冲突。"""
    target = tmp_path / "note.txt"
    target.write_text("original\n", encoding="utf-8")
    context = _context(tmp_path)

    result = _run(
        WriteFileTool(),
        {"path": "note.txt", "content": "replacement\n"},
        context,
    )

    assert result.is_error is False
    assert target.read_text(encoding="utf-8") == "replacement\n"


def test_edit_rejects_external_modification_after_read(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("value = 1\n", encoding="utf-8")
    context = _context(tmp_path)
    _run(ReadFileTool(), {"path": "note.txt"}, context)

    target.write_text("value = 1  # user edit\n", encoding="utf-8")

    result = _run(
        EditFileTool(),
        {
            "path": "note.txt",
            "old_string": "value = 1",
            "new_string": "value = 2",
        },
        context,
    )

    assert result.is_error is True
    assert "外部修改" in result.content
    assert target.read_text(encoding="utf-8") == "value = 1  # user edit\n"


def test_write_rejects_change_between_snapshot_and_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TOCTOU：读取与 rename 之间被改也必须拒绝。"""
    import krelcode.execution.tools.builtin.write_file as write_module

    target = tmp_path / "note.txt"
    target.write_text("original\n", encoding="utf-8")
    context = _context(tmp_path)
    _run(ReadFileTool(), {"path": "note.txt"}, context)

    original = write_module.read_text_file_with_snapshot

    def racing_read(path: Path):
        text, snapshot = original(path)
        path.write_text("raced\n", encoding="utf-8")
        return text, snapshot

    monkeypatch.setattr(write_module, "read_text_file_with_snapshot", racing_read)

    result = _run(
        WriteFileTool(),
        {"path": "note.txt", "content": "agent overwrite\n"},
        context,
    )

    assert result.is_error is True
    assert "写入失败" in result.content
    assert target.read_text(encoding="utf-8") == "raced\n"


def test_registry_is_isolated_between_sessions(tmp_path: Path) -> None:
    def build() -> AgentLoop:
        return AgentLoop(
            llm=MockProvider(scripted=["ok"]),
            registry=ToolRegistry([ReadFileTool(), WriteFileTool()]),
            tool_context=ToolContext(workspace_root=tmp_path),
            policy=AllowAllPolicy(),
            bus=EventBus(),
            system_prompt=build_system_prompt(),
        )

    first = build()
    second = build()
    registry_a = first.services.core.tool_context.services.file_versions
    registry_b = second.services.core.tool_context.services.file_versions

    assert registry_a is not None and registry_b is not None
    assert registry_a is not registry_b


def test_agent_loop_rejects_stale_write_between_steps(tmp_path: Path) -> None:
    """端到端：step 1 读取 → 外部修改 → step 2 写入必须失败。"""
    target = tmp_path / "note.txt"
    target.write_text("original\n", encoding="utf-8")

    calls = {"count": 0}

    async def gate() -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            target.write_text("user edit\n", encoding="utf-8")

    provider = MockProvider(scripted=[
        Message.assistant(tool_calls=[
            ToolCall("r1", "read_file", {"path": "note.txt"})]),
        Message.assistant(tool_calls=[
            ToolCall("w1", "write_file", {
                "path": "note.txt", "content": "agent overwrite\n"})]),
        "写入被拒绝，文件已被外部修改。",
    ])
    events: list[object] = []
    bus = EventBus()
    bus.subscribe(events.append)
    loop = AgentLoop(
        llm=provider,
        registry=ToolRegistry([ReadFileTool(), WriteFileTool()]),
        tool_context=ToolContext(workspace_root=tmp_path),
        policy=AllowAllPolicy(),
        bus=bus,
        system_prompt=build_system_prompt(),
        step_gate=gate,
    )

    reply = asyncio.run(loop.run("改一下 note.txt"))

    completed = [
        event for event in events if isinstance(event, ToolCallCompleted)
    ]
    write_results = [
        event for event in completed if event.tool_call.name == "write_file"
    ]
    assert len(write_results) == 1
    assert write_results[0].is_error is True
    assert "外部修改" in write_results[0].content
    assert target.read_text(encoding="utf-8") == "user edit\n"
    assert reply == "写入被拒绝，文件已被外部修改。"
