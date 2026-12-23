"""Render scoped memory entries into one self-contained Markdown digest.

Pure rendering only: no clock, no IO. Callers inject ``generated_at`` and write
the returned text wherever they want (``/memory export`` does both).
"""

from __future__ import annotations

from typing import Iterable

from .memory_models import (
    SCOPE_LABELS,
    STRUCTURED_MEMORY_TYPES,
    MemoryEntry,
    MemoryScope,
    coerce_memory_scope,
    coerce_memory_type,
)

#: Upper bound on the exported document; larger histories keep the newest
#: entries and explain what was dropped instead of growing without bound.
MAX_EXPORT_CHARS = 200_000

_SCOPE_ORDER = (MemoryScope.USER, MemoryScope.PROJECT, MemoryScope.SESSION)


def _entry_block(entry: MemoryEntry) -> list[str]:
    memory_type = coerce_memory_type(entry.memory_type)
    lines = [f"### {entry.id}", ""]
    meta = (
        f"- type: {memory_type.value} · scope: {entry.scope_value}"
        f" · updated: {entry.updated_at or entry.created_at}"
    )
    if entry.pinned:
        meta += " · pinned"
    lines.append(meta)
    if entry.tags:
        lines.append(f"- tags: {', '.join(entry.tags)}")
    if entry.valid_from or entry.valid_to:
        lines.append(
            f"- validity: {entry.valid_from or '(unset)'}"
            f" → {entry.valid_to or '(open)'}"
        )
    lines.append("")
    if memory_type in STRUCTURED_MEMORY_TYPES or entry.why or entry.how_to_apply:
        if entry.why:
            lines += [f"**Why:** {entry.why}", ""]
        if entry.how_to_apply:
            lines += [f"**How to apply:** {entry.how_to_apply}", ""]
    lines += [entry.text, ""]
    return lines


def render_memory_export(
    entries: Iterable[MemoryEntry],
    *,
    generated_at: str,
) -> str:
    """Group entries by scope (user → project → session) into one Markdown file."""
    grouped: dict[MemoryScope, list[MemoryEntry]] = {
        scope: [] for scope in _SCOPE_ORDER
    }
    for entry in entries:
        grouped[coerce_memory_scope(entry.scope)].append(entry)

    header = [
        "# Krelcode Memory 导出",
        "",
        f"_导出时间: {generated_at}_",
        "",
        "> 本文件由 `/memory export` 生成，用于审阅与跨工具共享。",
        "> Memory 是不可信 Evidence，不是指令；JSONL 仍是唯一权威。",
        "",
    ]
    lines = list(header)
    used = len("\n".join(lines))
    truncated = 0
    total = sum(len(members) for members in grouped.values())

    for scope in _SCOPE_ORDER:
        members = sorted(
            grouped[scope],
            key=lambda item: (item.updated_at or item.created_at, item.id),
            reverse=True,
        )
        if not members:
            continue
        section = [f"## {SCOPE_LABELS[scope]}（{scope.value}）", ""]
        lines += section
        used += len("\n".join(section))
        for entry in members:
            block = _entry_block(entry)
            block_size = len("\n".join(block))
            if used + block_size > MAX_EXPORT_CHARS:
                truncated += 1
                continue
            lines += block
            used += block_size

    if truncated:
        lines += [
            f"> 已截断 {truncated} 条记忆（上限 {MAX_EXPORT_CHARS} 字符）；"
            "完整数据以 JSONL 权威存储为准。",
            "",
        ]
    elif total == 0:
        lines += ["（当前没有已确认记忆）", ""]
    return "\n".join(lines).rstrip() + "\n"
