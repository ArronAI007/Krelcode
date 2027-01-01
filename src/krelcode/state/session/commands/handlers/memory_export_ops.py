"""Slash-command handler for ``/memory export``."""

from __future__ import annotations

import shlex
import time
from pathlib import Path
from typing import Optional

from krelcode.core.layout import WorkspaceLayout
from ....session.memory import MemoryStore
from ....session.memory_export import render_memory_export
from ....session.memory_models import SCOPE_LABELS, MemoryScope, coerce_memory_scope
from ..context import CommandContext
from ..types import CommandResult
from .memory_governance_ops import record_read_result


def _ok(*output: str) -> CommandResult:
    return CommandResult(handled=True, output=tuple(output))


def _parts(raw: str) -> list[str]:
    try:
        return shlex.split(raw) if raw.strip() else []
    except ValueError:
        return raw.split()


def _parse_export_args(rest: str) -> tuple[Optional[MemoryScope], Optional[Path]]:
    tokens = _parts(rest)
    scope: Optional[MemoryScope] = None
    if tokens:
        try:
            scope = coerce_memory_scope(tokens[0])
            tokens = tokens[1:]
        except ValueError:
            scope = None
    target = Path(" ".join(tokens)).expanduser() if tokens else None
    return scope, target


async def export_result(
    ctx: CommandContext, store: MemoryStore, rest: str,
) -> CommandResult:
    scope, target = _parse_export_args(rest)
    scopes = (scope,) if scope is not None else None
    label = SCOPE_LABELS[scope] if scope is not None else "全部"
    entries = store.list(limit=0, scopes=scopes)
    record_read_result(
        ctx, store, read_kind="command_export", entries=entries)
    if not entries:
        return _ok(f"  [memory] {label}作用域当前没有已确认记忆可导出")
    text = render_memory_export(
        entries,
        generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
    )
    try:
        if target is None:
            directory = WorkspaceLayout.for_workspace(ctx.workspace_root).exports
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"memory-{time.strftime('%Y%m%d-%H%M%S')}.md"
        else:
            if target.parent and not target.parent.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    except OSError as exc:
        return _ok(f"  [memory] 导出失败: {exc}")
    return _ok(
        f"  [memory] 已导出{label}记忆 {len(entries)} 条: {target}",
        "  提示: JSONL 仍是唯一权威；此 Markdown 可供审阅或跨工具共享",
    )
