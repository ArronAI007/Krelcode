"""Memory governance command projections and mutation helpers."""

from __future__ import annotations

import shlex
from typing import Iterable, Mapping, Sequence

from krelcode.core.events import AgentEvent
from krelcode.core.context_events import MemoryGovernanceChanged
from ....session.memory import MemoryStore
from ....session.memory_lineage import MemoryLineageStore
from ....session.memory_models import MemoryEntry, coerce_memory_scope
from ..context import CommandContext
from ..types import CommandResult


def ok(*output: str) -> CommandResult:
    return CommandResult(handled=True, output=tuple(output))


def entry_lines(entries: Iterable[MemoryEntry]) -> list[str]:
    lines: list[str] = []
    for entry in reversed(tuple(entries)):
        scope = coerce_memory_scope(entry.scope)
        pinned = " · pinned" if entry.pinned else ""
        lines.append(
            f"  {entry.id} · {scope.value}/{entry.kind_value}"
            f" · type={entry.memory_type_value}{pinned}"
            f" · sensitivity={entry.sensitivity_value}"
            f" · {entry.text}")
    return lines


def parse_correction(
    rest: str,
) -> tuple[str, str, dict[str, str]]:
    try:
        tokens = shlex.split(rest) if rest.strip() else []
    except ValueError:
        tokens = rest.split()
    if len(tokens) < 2:
        raise ValueError
    entry_id = tokens[0]
    text_tokens: list[str] = []
    options = {"why": "", "how": "", "reason": ""}
    aliases = {"--why": "why", "--how": "how", "--reason": "reason"}
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in aliases and index + 1 < len(tokens):
            options[aliases[token]] = tokens[index + 1]
            index += 2
            continue
        matched = next(
            (name for name in aliases if token.startswith(name + "=")),
            "",
        )
        if matched:
            options[aliases[matched]] = token.split("=", 1)[1]
            index += 1
            continue
        text_tokens.append(token)
        index += 1
    text = " ".join(text_tokens).strip()
    if not text:
        raise ValueError
    return entry_id, text, options


async def governance_changed(
    ctx: CommandContext,
    *,
    memory_id: str,
    action: str,
    scope: str = "",
    kind: str = "",
    previous_revision: int = 0,
    revision: int = 0,
    tombstone_ids: Sequence[str] = (),
    affected_ids: Sequence[str] = (),
    reason: str = "",
    policy_version: str = "",
    index_latency_ms: float = 0.0,
) -> None:
    await _emit(ctx, MemoryGovernanceChanged(
        memory_id=memory_id,
        action=action,
        scope=scope,
        kind=kind,
        previous_revision=max(0, int(previous_revision)),
        revision=max(0, int(revision)),
        tombstone_ids=tuple(tombstone_ids),
        affected_ids=tuple(affected_ids),
        reason=str(reason or ""),
        policy_version=str(policy_version or ""),
        index_latency_ms=max(0.0, float(index_latency_ms)),
        operator=str(
            getattr(getattr(ctx.tool_context, "principal", None),
                    "subject", "") or ""),
    ))


def trace_result(store: MemoryStore, rest: str) -> CommandResult:
    token = rest.split(maxsplit=1)[0] if rest else ""
    if not token:
        return ok("  用法: /memory trace <memory-id|candidate-id>")
    records = MemoryLineageStore(
        store.memory_dir / "lineage.jsonl").trace(token)
    if not records:
        return ok(f"  [memory lineage] 未找到记录: {token}")
    lines = [f"  [memory lineage] {len(records)} 个事件"]
    for lineage_item in records:
        identity = (
            lineage_item.memory_id
            or lineage_item.candidate_id
            or lineage_item.subject_id
        )
        details = [
            lineage_item.at,
            lineage_item.action,
            f"id={identity}",
        ]
        if lineage_item.scope:
            details.append(f"scope={lineage_item.scope}")
        if lineage_item.revision:
            details.append(f"rev={lineage_item.revision}")
        if lineage_item.request_hash:
            details.append(
                f"request={lineage_item.request_hash[:12]}")
        if lineage_item.principal_id:
            details.append(f"principal={lineage_item.principal_id}")
        if lineage_item.candidate_id:
            details.append(f"candidate={lineage_item.candidate_id}")
        lines.append("  " + " · ".join(details))
    lines.append(
        "  lineage 只记录身份、hash、scope、revision 与 action，不包含记忆正文")
    return ok(*lines)


def access_result(ctx: CommandContext) -> CommandResult:
    capability = (
        getattr(ctx.tool_context.runtime, "capability_grant", None)
        if ctx.tool_context is not None else None
    )
    access = getattr(capability, "memory_access", None)
    if access is None:
        return ok(
            "  [memory access] 当前 Agent 没有显式 grant；"
            "使用本地默认 scope/identity 过滤")
    return ok(
        f"  [memory access] grant={access.grant_id}"
        f" · agent={access.agent_id or '(current)'}"
        f" · read={str(access.read).lower()}"
        f" · allow_all={str(access.allow_all).lower()}",
        f"  scopes={','.join(access.scopes) or '(none)'}"
        f" · types={','.join(access.memory_types) or '(none)'}"
        f" · sensitivities={','.join(access.sensitivities) or '(none)'}"
        f" · ids={len(access.memory_ids)}")


def metrics_result(
    store: MemoryStore,
    *,
    dream: object | None = None,
) -> CommandResult:
    lineage_summary = MemoryLineageStore(
        store.memory_dir / "lineage.jsonl").latency_summary()
    write = lineage_summary["write_index_latency_ms"]
    revoke = lineage_summary["revocation_propagation_ms"]
    assert isinstance(write, Mapping)
    assert isinstance(revoke, Mapping)
    lines = [
        "  [memory metrics] propagation latency (ms)",
        f"  write index · n={lineage_summary['diagnostic_write_samples']}"
        f" · P50={write['p50']:.3f} · P95={write['p95']:.3f}"
        f" · P99={write['p99']:.3f} · max={write['max']:.3f}",
        f"  revoke/delete visibility · n={lineage_summary['revocation_samples']}"
        f" · P50={revoke['p50']:.3f} · P95={revoke['p95']:.3f}"
        f" · P99={revoke['p99']:.3f} · max={revoke['max']:.3f}",
        "  数据来自本地 lineage；样本为显式 Memory 变更，不是外部索引副本",
    ]
    queue_metrics = getattr(dream, "queue_metrics", None)
    if callable(queue_metrics):
        data = queue_metrics()
        if isinstance(data, Mapping):
            lines.append(
                "  auto-dream outbox · "
                f"pending={int(str(data.get('pending_jobs') or 0))}"
                f" · failed={int(str(data.get('failed_jobs') or 0))}"
                f" · p95={float(str(data.get('propagation_p95_ms') or 0.0)):.3f}ms"
            )
    return ok(*lines)


async def _emit(ctx: CommandContext, event: AgentEvent) -> None:
    bus = ctx.loop.services.core.bus
    if bus is not None:
        await bus.emit(event)


__all__ = [
    "access_result",
    "entry_lines",
    "governance_changed",
    "metrics_result",
    "parse_correction",
    "trace_result",
]
