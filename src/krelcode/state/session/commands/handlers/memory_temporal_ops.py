"""Slash-command handlers for temporal validity and as-of memory search."""

from __future__ import annotations

import shlex
from typing import Optional

from krelcode.core.tokens import estimate_text_tokens
from ....session.memory import MemoryStore, sync_memory_fragment
from ....session.memory_models import (
    MemoryEntry,
    MemoryScope,
    coerce_memory_scope,
)
from ....session.memory_time_utils import parse_memory_timestamp
from ..context import CommandContext
from ..types import CommandResult
from .memory_governance_ops import entry_lines, governance_changed, record_read_result


def _ok(*output: str) -> CommandResult:
    return CommandResult(handled=True, output=tuple(output))


def _parts(raw: str) -> list[str]:
    try:
        return shlex.split(raw) if raw.strip() else []
    except ValueError:
        return raw.split()


def _resolve_entry(store: MemoryStore, token: str) -> Optional[MemoryEntry]:
    entries = store.list(limit=0, include_inactive=True)
    target = str(token or "").strip()
    if not target:
        return None
    exact = next((entry for entry in entries if entry.id == target), None)
    if exact is not None:
        return exact
    matches = [entry for entry in entries if entry.id.endswith(target)]
    return matches[-1] if len(matches) == 1 else None


async def invalidate_result(
    ctx: CommandContext, store: MemoryStore, rest: str
) -> CommandResult:
    tokens = _parts(rest)
    if not tokens:
        return _ok(
            "  用法: /memory invalidate <id> "
            "[--at <ISO|epoch>] [--reason <说明>]")
    entry_id = tokens[0]
    at_value = ""
    reason = ""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--at" and index + 1 < len(tokens):
            at_value = tokens[index + 1]
            index += 2
            continue
        if token.startswith("--at="):
            at_value = token.split("=", 1)[1]
            index += 1
            continue
        if token == "--reason":
            collected: list[str] = []
            index += 1
            while index < len(tokens) and not tokens[index].startswith("--"):
                collected.append(tokens[index])
                index += 1
            reason = " ".join(collected).strip()
            continue
        if token.startswith("--reason="):
            reason = token.split("=", 1)[1]
            index += 1
            continue
        index += 1
    if at_value and parse_memory_timestamp(at_value) is None:
        return _ok(f"  [memory] 无效时间: {at_value}")
    existing = _resolve_entry(store, entry_id)
    try:
        updated = store.invalidate(
            entry_id,
            at=at_value or None,
            reason=reason or "memory invalidated",
            scope=existing.scope if existing is not None else None,
        )
    except (OSError, ValueError) as exc:
        return _ok(f"  [memory] 失效失败: {exc}")
    if updated is None:
        return _ok(f"  [memory] 未找到: {entry_id}")
    sync_memory_fragment(ctx.loop, store)
    await governance_changed(
        ctx,
        memory_id=updated.id,
        action="invalidated",
        scope=updated.scope_value,
        kind=updated.kind_value,
        previous_revision=max(1, updated.revision - 1),
        revision=updated.revision,
        reason=reason or "memory invalidated",
        index_latency_ms=store.mutation_latency_ms(updated.id),
        entry=updated,
    )
    return _ok(
        f"  [memory] 已关闭有效期: {updated.id}"
        f" · valid_to={updated.valid_to}")


async def search_result(
    ctx: CommandContext, store: MemoryStore, rest: str
) -> CommandResult:
    query = rest.strip()
    usage = "  用法: /memory search <关键词> [--scope <scope>] [--as-of <ISO|epoch>]"
    if not query:
        return _ok(usage)
    tokens = _parts(query)
    scopes: Optional[tuple[MemoryScope, ...]] = None
    as_of_value = ""
    if "--scope" in tokens:
        index = tokens.index("--scope")
        if index + 1 >= len(tokens):
            return _ok(usage)
        try:
            scopes = (coerce_memory_scope(tokens[index + 1]),)
        except ValueError as exc:
            return _ok(f"  [memory] {exc}")
        tokens = tokens[:index] + tokens[index + 2:]
    if "--as-of" in tokens:
        index = tokens.index("--as-of")
        if index + 1 >= len(tokens):
            return _ok(usage)
        as_of_value = tokens[index + 1]
        tokens = tokens[:index] + tokens[index + 2:]
    if as_of_value and parse_memory_timestamp(as_of_value) is None:
        return _ok(f"  [memory] 无效 as_of 时间: {as_of_value}")
    query = " ".join(tokens).strip()
    if not query:
        return _ok(usage)
    entries = store.search(
        query, limit=10, scopes=scopes, as_of=as_of_value or None)
    record_read_result(
        ctx, store, read_kind="command_search",
        entries=entries, query=query)
    if not entries:
        return _ok(f"  [memory] 没有匹配: {query}")
    lines = [f"  [memory search] {len(entries)} 条"]
    lines.extend(entry_lines(entries))
    return _ok(*lines)
