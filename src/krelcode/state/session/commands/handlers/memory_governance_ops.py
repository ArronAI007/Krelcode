"""Memory governance command projections and mutation helpers."""

from __future__ import annotations

import shlex
from typing import Iterable, Mapping, Optional, Sequence, TypedDict

from krelcode.core.events import AgentEvent
from krelcode.core.context_events import MemoryGovernanceChanged, MemoryWritten
from krelcode.core.trace_spans import ExecutionTraceContext, execution_trace_context
from ....session.memory import (
    MemoryLifecycleReaper,
    MemoryStore,
    MemoryTombstoneBlocked,
    sync_memory_fragment,
)
from ....session.memory_dream import persist_reaper_state
from ....session.memory_context import (
    record_memory_failure as _record_failure,
    record_read as _record_read,
)
from ....session.memory_lineage import (
    EntryOperationFields,
    MemoryLineageStore,
    entry_operation_fields,
    execution_context_from_loop,
)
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


class MemoryEventFields(TypedDict, total=False):
    trace_id: str
    span_id: str
    parent_span_id: str
    turn_id: str
    step: int
    session_id: str
    run_id: str
    task_id: str
    agent_id: str
    confidence: float
    ttl_seconds: float | None
    valid_to: str
    expires_at: float | None
    memory_type: str
    origin: str
    stability_layer: str
    sensitivity: str


def command_memory_context(ctx: CommandContext) -> ExecutionTraceContext:
    return execution_context_from_loop(ctx.loop, source="memory_command")


def memory_event_fields(
    ctx: CommandContext,
    entry: Optional[MemoryEntry] = None,
) -> MemoryEventFields:
    context = command_memory_context(ctx)
    entry_fields: EntryOperationFields = entry_operation_fields(entry)
    return {
        "trace_id": context.trace_id,
        "span_id": context.span_id,
        "parent_span_id": context.parent_span_id,
        "turn_id": context.turn_id,
        "step": context.step,
        "session_id": context.session_id,
        "run_id": context.run_id,
        "task_id": context.task_id,
        "agent_id": context.agent_id,
        **entry_fields,
    }


def record_read_result(
    ctx: CommandContext,
    store: MemoryStore,
    *,
    read_kind: str,
    entries: Sequence[MemoryEntry] = (),
    ids: Sequence[str] = (),
    query: str = "",
    tokens: int = 0,
    status: str = "ok",
) -> None:
    scope = ""
    if entries:
        scopes = {item.scope_value for item in entries}
        if len(scopes) == 1:
            scope = next(iter(scopes))
    _record_read(
        store,
        read_kind=read_kind,
        entries=entries,
        entry_ids=ids,
        query=query,
        tokens=tokens,
        status=status,
        source="memory_command",
        context=execution_context_from_loop(
            ctx.loop, source="memory_command"),
        scope=scope,
    )


def record_command_failure(
    ctx: CommandContext,
    store: MemoryStore,
    *,
    operation: str,
    action: str = "failed",
    error: object = "",
    memory_id: str = "",
    scope: str = "",
    kind: str = "",
    entry: Optional[MemoryEntry] = None,
) -> None:
    context = execution_context_from_loop(
        ctx.loop, source="memory_command")
    fields = entry_operation_fields(entry)
    _record_failure(
        store,
        operation=operation,
        action=action,
        error=error,
        memory_id=memory_id or str(getattr(entry, "id", "") or ""),
        scope=scope or str(getattr(entry, "scope_value", "") or ""),
        kind=kind or str(getattr(entry, "kind_value", "") or ""),
        source="memory_command",
        reason=str(error or "")[:240],
        context=context,
        metadata={
            "confidence": fields["confidence"],
            "memory_type": fields["memory_type"],
            "sensitivity": fields["sensitivity"],
        },
    )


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
    entry: Optional[MemoryEntry] = None,
    deletion_manifest: Optional[Mapping[str, object]] = None,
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
        source="memory_command",
        deletion_manifest=dict(deletion_manifest or {}),
        **memory_event_fields(ctx, entry),
    ))


async def forget_result(
    ctx: CommandContext,
    store: MemoryStore,
    operation: str,
    rest: str,
) -> CommandResult:
    try:
        tokens = shlex.split(rest) if rest.strip() else []
    except ValueError:
        tokens = rest.split()
    if not tokens:
        return ok(
            f"  用法: /memory {operation} <id> "
            "[--mode hard_delete|quarantine] [--dry-run] [--reason <说明>]")
    entry_id = tokens[0]
    mode = "hard_delete"
    dry_run = False
    reason = ""
    scrub_flag: bool | None = None
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--dry-run":
            dry_run = True
            index += 1
            continue
        if token == "--scrub-residuals":
            scrub_flag = True
            index += 1
            continue
        if token == "--no-scrub-residuals":
            scrub_flag = False
            index += 1
            continue
        if token in {"--mode", "--reason"} and index + 1 < len(tokens):
            value = tokens[index + 1]
            if token == "--mode":
                mode = value.strip().lower()
            else:
                reason = value
            index += 2
            continue
        if token.startswith("--mode="):
            mode = token.split("=", 1)[1].strip().lower()
            index += 1
            continue
        if token.startswith("--reason="):
            reason = token.split("=", 1)[1]
            index += 1
            continue
        index += 1
    if mode not in {"hard_delete", "quarantine"}:
        return ok("  [memory] --mode 只支持 hard_delete|quarantine")
    before = next((
        item for item in store.list(limit=0, include_inactive=True)
        if item.id == entry_id
    ), None)
    try:
        report = store.forget(
            entry_id,
            mode=mode,
            dry_run=dry_run,
            scrub_residuals=scrub_flag,
            reason=reason or (
                "user forget" if operation == "forget" else "user remove"),
        )
    except (OSError, ValueError, MemoryTombstoneBlocked) as exc:
        record_command_failure(
            ctx, store, operation="delete",
            action=(
                "delete_blocked"
                if isinstance(exc, MemoryTombstoneBlocked)
                else "delete_failed"),
            error=exc, memory_id=entry_id, scope="", kind="",
            entry=before,
        )
        return ok(f"  [memory] 删除失败: {exc}")
    raw_manifest = (
        report.plan.evidence.get("deletion")
        if report.plan is not None else None
    )
    manifest = dict(raw_manifest) if isinstance(raw_manifest, Mapping) else {}
    if dry_run:
        raw_purge = manifest.get("purge")
        purge = raw_purge if isinstance(raw_purge, Mapping) else {}
        scan = manifest.get("residual_scan")
        scan = scan if isinstance(scan, Mapping) else {}
        affected = manifest.get("affected_ids")
        affected_ids = (
            [str(item) for item in affected]
            if isinstance(affected, (list, tuple)) else []
        )
        lines = [
            f"  [memory] dry-run: 将删除 {entry_id}",
            f"  mode={mode} · affected={len(affected_ids)}"
            f" · status={manifest.get('status', 'planned')}"
            f" · scrub_residuals={manifest.get('scrub_residuals')}",
        ]
        if affected_ids:
            lines.append(
                "  cascade: " + ", ".join(affected_ids[:16])
                + (f" … +{len(affected_ids) - 16}"
                   if len(affected_ids) > 16 else ""))
        lines.append(
            f"  purge: candidates={purge.get('candidates_removed', 0)}"
            f" dream={purge.get('dream_redacted', 0)}"
            f" exports={purge.get('exports_redacted', 0)}"
            f" backups={purge.get('backup_records_removed', 0)}")
        lines.append(
            f"  residual_scan: scanned={scan.get('scanned_files', 0)}"
            f" hit_files={scan.get('hit_files', 0)}"
            f" hits={scan.get('hits', 0)}"
            f" scrubbed_files={scan.get('scrubbed_files', 0)}")
        return ok(*lines)
    if mode == "quarantine":
        if not report.quarantined_ids:
            return ok(f"  [memory] 未找到: {entry_id}")
        sync_memory_fragment(ctx.loop, store)
        await governance_changed(
            ctx,
            memory_id=entry_id,
            action="quarantined",
            scope=before.scope_value if before is not None else "",
            kind=before.kind_value if before is not None else "",
            affected_ids=report.quarantined_ids,
            reason=(
                reason or (
                    "user forget" if operation == "forget"
                    else "user remove")),
            index_latency_ms=0.0,
            entry=before,
            deletion_manifest=manifest,
        )
        return ok(
            f"  [memory] 已隔离: {entry_id}"
            f" · {len(report.quarantined_ids)} 条")
    removed = report.removed
    if removed is None:
        return ok(f"  [memory] 未找到: {entry_id}")
    sync_memory_fragment(ctx.loop, store)
    await _emit(ctx, MemoryWritten(
        memory_id=removed.id,
        action="removed",
        scope=removed.scope_value,
        kind=removed.kind_value,
        tokens=0,
        source=removed.source or "manual",
        reason=str(manifest.get("reason") or ""),
        index_latency_ms=store.mutation_latency_ms(removed.id),
        **memory_event_fields(ctx, removed),
    ))
    await governance_changed(
        ctx,
        memory_id=removed.id,
        action="deleted",
        scope=removed.scope_value,
        kind=removed.kind_value,
        previous_revision=removed.revision,
        tombstone_ids=report.tombstone_ids,
        affected_ids=report.removed_ids or (removed.id,),
        reason=str(manifest.get("reason") or ""),
        index_latency_ms=store.mutation_latency_ms(removed.id),
        entry=removed,
        deletion_manifest=manifest,
    )
    raw_purge = manifest.get("purge")
    purge = raw_purge if isinstance(raw_purge, Mapping) else {}
    extras = [
        f"purge: candidates={purge.get('candidates_removed', 0)}"
        f" dream={purge.get('dream_redacted', 0)}"
        f" exports={purge.get('exports_redacted', 0)}"
        f" backups={purge.get('backup_records_removed', 0)}",
    ]
    residual = manifest.get("residual_stores")
    if isinstance(residual, (list, tuple)) and residual:
        extras.append(
            "residual: " + ", ".join(str(item) for item in residual))
    scan = manifest.get("residual_scan")
    if isinstance(scan, Mapping):
        extras.append(
            f"residual_scan: hit_files={scan.get('hit_files', 0)}"
            f" hits={scan.get('hits', 0)}"
            f" scrubbed_files={scan.get('scrubbed_files', 0)}")
    return ok(f"  [memory] 已删除: {removed.id}", *extras)


async def reap_result(
    ctx: CommandContext,
    store: MemoryStore,
    rest: str,
) -> CommandResult:
    try:
        tokens = shlex.split(rest) if rest.strip() else []
    except ValueError:
        tokens = rest.split()
    dry_run = "--dry-run" in tokens
    allow_hard_delete = "--allow-hard-delete" in tokens
    confirm_hard_delete = "--confirm-hard-delete" in tokens
    scopes = None
    if "--scope" in tokens:
        index = tokens.index("--scope")
        if index + 1 >= len(tokens):
            return ok(
                "  用法: /memory reap [--dry-run] [--scope <scope>] "
                "[--allow-hard-delete --confirm-hard-delete]")
        try:
            scopes = (coerce_memory_scope(tokens[index + 1]),)
        except ValueError as exc:
            return ok(f"  [memory] {exc}")
    result = MemoryLifecycleReaper(store).reap(
        scopes=scopes,
        dry_run=dry_run,
        allow_hard_delete=allow_hard_delete,
        confirm_hard_delete=confirm_hard_delete,
    )
    persist_reaper_state(store, result)
    if not dry_run:
        sync_memory_fragment(ctx.loop, store)
    lines = [
        f"  [memory reap] processed={result.processed}"
        f" · dry_run={str(result.dry_run).lower()}",
        f"  decay={len(result.decayed)} archive={len(result.archived)}"
        f" block_reads={len(result.read_blocked)}"
        f" quarantine={len(result.quarantined)} delete={len(result.deleted)}"
        f" legal_hold={len(result.legal_hold)} keep={len(result.kept)}",
    ]
    if result.errors:
        lines.append(f"  errors: {'; '.join(result.errors[:5])}")
    return ok(*lines)


def trace_result(ctx: CommandContext, store: MemoryStore, rest: str) -> CommandResult:
    token = rest.split(maxsplit=1)[0] if rest else ""
    if not token:
        return ok("  用法: /memory trace <memory-id|candidate-id>")
    record_read_result(
        ctx, store, read_kind="command_trace", ids=(token,))
    records = list(MemoryLineageStore(
        store.memory_dir / "lineage.jsonl").trace(token))
    user_records = MemoryLineageStore(
        store.user_memory_dir / "lineage.jsonl").trace(token)
    if user_records:
        by_id = {item.event_id: item for item in (*records, *user_records)}
        records = sorted(
            by_id.values(), key=lambda item: (item.at, item.event_id))[-200:]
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
    metrics_getter = getattr(store, "integrity_metrics", None)
    if callable(metrics_getter):
        integrity = metrics_getter()
        if isinstance(integrity, Mapping):
            lines.append(
                "  integrity · "
                f"files={int(str(integrity.get('scanned_files') or 0))}"
                f" · valid={int(str(integrity.get('valid_entries') or 0))}"
                f" · corrupted_lines={int(str(integrity.get('corrupted_lines') or 0))}"
                f" · quarantined={len(integrity.get('quarantine_paths') or ())}"
            )
    lines.extend(_health_lines(store))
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



def _health_lines(store: MemoryStore) -> list[str]:
    getter = getattr(store, "memory_health_report", None)
    if not callable(getter):
        return []
    report = getter()
    freshness = report.freshness
    retrieval = report.retrieval_quality
    consistency = report.consistency
    lines = [
        "  freshness · "
        f"entries={freshness.entry_count}"
        f" · verified={freshness.verified_count}"
        f" · never_verified={freshness.never_verified_count}"
        f" · expired={freshness.expired_count}"
        f" · age_p50={freshness.age_seconds_p50 / 86_400.0:.2f}d"
        f" · age_p95={freshness.age_seconds_p95 / 86_400.0:.2f}d",
        "  retrieval_quality · "
        f"samples={retrieval.sample_count}"
        f" · returned={retrieval.returned_count}"
        f" · avg_relevance={retrieval.average_relevance:.3f}"
        f" · p50={retrieval.p50_relevance:.3f}"
        f" · p95={retrieval.p95_relevance:.3f}"
        f" · low_rate={retrieval.low_relevance_rate:.3f}",
        "  consistency · "
        f"entries={consistency.entry_count}"
        f" · conflict_pairs={consistency.conflict_pair_count}"
        f" · conflicting_entries={consistency.conflicting_entry_count}"
        f" · conflict_rate={consistency.conflict_rate:.3f}",
    ]
    return lines


async def health_result(
    ctx: CommandContext,
    store: MemoryStore,
    rest: str,
) -> CommandResult:
    del rest
    getter = getattr(store, "memory_health_report", None)
    if not callable(getter):
        return ok("  [memory health] MemoryStore 不支持健康报告")
    report = getter()
    lines = ["  [memory health]"]
    lines.extend(_health_lines(store))
    ttl_seconds = float(getattr(store, "ttl_seconds", report.ttl_seconds))
    factor = float(getattr(store, "ttl_downweight_factor", report.ttl_downweight_factor))
    lines.append(
        f"  ttl · seconds={int(ttl_seconds)}"
        f" · days={ttl_seconds / 86_400.0:.2f}"
        f" · expired_downweight={factor:.2f}")
    expired = [
        item for item in report.freshness.entries if item.freshness.expired
    ][:10]
    if expired:
        lines.append(
            "  expired_ids · " + ", ".join(item.memory_id for item in expired))
    conflicts = report.consistency.conflicts[:10]
    if conflicts:
        lines.append(
            "  conflicts · " + ", ".join(
                f"{item.memory_id}<->{item.other_id}" for item in conflicts))
    return ok(*lines)

async def _emit(ctx: CommandContext, event: AgentEvent) -> None:
    bus = ctx.loop.services.core.bus
    if bus is not None:
        with execution_trace_context(command_memory_context(ctx)):
            await bus.emit(event)



async def integrity_result(
    ctx: CommandContext,
    store: MemoryStore,
    rest: str,
) -> CommandResult:
    try:
        tokens = shlex.split(rest) if rest.strip() else []
    except ValueError:
        tokens = rest.split()
    quarantine = "--quarantine" in tokens
    scope_tokens = [token for token in tokens if token != "--quarantine"]
    if len(scope_tokens) > 1:
        return ok("  用法: /memory integrity [user|project|session] [--quarantine]")
    scopes = None
    if scope_tokens:
        try:
            scopes = (coerce_memory_scope(scope_tokens[0]),)
        except ValueError as exc:
            return ok(f"  [memory integrity] {exc}")
    report = (
        store.quarantine_corrupt_files(scopes=scopes)
        if quarantine else store.scan_integrity(scopes=scopes)
    )
    lines = [
        f"  [memory integrity] {'OK' if report.ok else 'CORRUPTED'}"
        f" · files={len(report.files)}"
        f" · corrupted_lines={report.corrupted_lines}",
    ]
    for item in report.files:
        lines.append(
            f"  {item.scope} · scanned={item.scanned_lines}"
            f" · valid={item.valid_entries}"
            f" · corrupted={len(item.issues)} · {item.path}"
        )
        for issue in item.issues[:20]:
            lines.append(
                f"    line {issue.line_number}: {issue.error_code}")
        if len(item.issues) > 20:
            lines.append(
                f"    …另有 {len(item.issues) - 20} 个损坏条目")
        if item.quarantine_path:
            lines.append(f"    quarantine: {item.quarantine_path}")
    if quarantine and report.quarantine_paths:
        await _emit(ctx, MemoryGovernanceChanged(
            memory_id="memory:integrity",
            action="integrity_quarantined",
            scope=scopes[0].value if scopes else "all",
            kind="memory_file",
            reason=(
                f"quarantined {len(report.quarantine_paths)} corrupted "
                "memory files"),
            source="memory_integrity",
            deletion_manifest={
                "quarantine_paths": list(report.quarantine_paths),
                "corrupted_lines": report.corrupted_lines,
            },
        ))
    lines.append(
        "  损坏行不会进入模型上下文；--quarantine 会保留 0600 隔离副本")
    return ok(*lines)

__all__ = [
    "access_result",
    "entry_lines",
    "governance_changed",
    "health_result",
    "integrity_result",
    "metrics_result",
    "parse_correction",
    "trace_result",
]
