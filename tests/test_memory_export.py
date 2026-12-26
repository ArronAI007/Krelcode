"""`/memory export`: readable Markdown digest of scoped memory."""

from __future__ import annotations

import asyncio
from pathlib import Path

from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.contracts.tool import ToolContext
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.state.session.controller import SessionController
from krelcode.state.session.memory import MemoryScope, MemoryStore, MemoryType
from krelcode.state.session.memory_export import MAX_EXPORT_CHARS, render_memory_export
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


def test_render_memory_export_groups_scopes_and_structured_fields(tmp_path: Path):
    store = MemoryStore(
        tmp_path,
        path=tmp_path / ".krelcode" / "memory" / "entries.jsonl",
        user_path=tmp_path / "home" / "entries.jsonl",
    )
    project = store.add(
        "release uses make release",
        memory_type=MemoryType.PROJECT,
        topic="release",
        why="Release errors affect production.",
        how_to_apply="Check before deploying.",
    )
    store.add(
        "prefer concise answers",
        memory_type=MemoryType.USER,
        scope=MemoryScope.USER,
    )
    text = render_memory_export(store.list(limit=0), generated_at="2026-12-23 10:00:00")

    assert "Krelcode Memory 导出" in text
    assert "不可信 Evidence" in text
    assert "## 用户（user）" in text
    assert "## 项目（project）" in text
    assert project.id in text
    assert "**Why:** Release errors affect production." in text
    assert "**How to apply:** Check before deploying." in text
    # 用户作用域段落出现在项目作用域之前
    assert text.index("## 用户（user）") < text.index("## 项目（project）")


def test_render_memory_export_truncates_and_explains(tmp_path: Path, monkeypatch):
    import krelcode.state.session.memory_export as memory_export

    store = MemoryStore(
        tmp_path,
        path=tmp_path / ".krelcode" / "memory" / "entries.jsonl",
        user_path=tmp_path / "home" / "entries.jsonl",
    )
    for index in range(3):
        store.add(f"entry {index} " + "x" * 200, topic=f"t{index}")
    full = render_memory_export(
        store.list(limit=0), generated_at="2026-12-23 10:00:00")
    assert "已截断" not in full
    assert len(full) <= MAX_EXPORT_CHARS

    monkeypatch.setattr(memory_export, "MAX_EXPORT_CHARS", 900)
    truncated = render_memory_export(
        store.list(limit=0), generated_at="2026-12-23 10:00:00")
    assert "已截断" in truncated
    assert len(truncated) < len(full)


def test_memory_export_command_writes_markdown(tmp_path: Path):
    controller = _controller(tmp_path)
    asyncio.run(controller.execute_command(
        "/memory add deploy uses make release --scope project "
        "--type project --why \"release gate\" --how \"run make release\" "
        "--topic release"))
    target = tmp_path / "out.md"
    result = asyncio.run(controller.execute_command(f"/memory export {target}"))
    assert result.handled
    assert any("已导出" in line for line in result.output)
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    assert "deploy uses make release" in content
    assert "**Why:** release gate" in content


def test_memory_export_command_one_scope_and_no_entries(tmp_path: Path):
    controller = _controller(tmp_path)
    empty = asyncio.run(controller.execute_command("/memory export"))
    assert any("没有已确认记忆可导出" in line for line in empty.output)

    asyncio.run(controller.execute_command(
        "/memory add user preference --scope user"))
    asyncio.run(controller.execute_command(
        "/memory add project fact --scope project --type project "
        "--why \"w\" --how \"h\""))
    scoped = tmp_path / "user.md"
    result = asyncio.run(controller.execute_command(
        f"/memory export user {scoped}"))
    content = scoped.read_text(encoding="utf-8")
    assert "user preference" in content
    assert "project fact" not in content
    assert any("用户记忆 1 条" in line for line in result.output)
