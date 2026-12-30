"""Append-only multi-dimensional storage, index and model cost ledger."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from ..contracts.cost_governance import (
    CostAggregate,
    CostCategory,
    CostDimensions,
    CostLedgerEntry,
    CostRollupReport,
    TokenBudgetAlert,
    TokenBudgetReport,
    TokenUsageBucket,
    TokenUsageRecord,
    TokenWindowUsage,
)
from krelcode.contracts.state_objects import StateObjectManifest
from ..contracts.storage_lifecycle import StorageLifecycleEvent
from ..core.durable_files import fsync_directory
from .models import EventEnvelope
from .settings import TokenBudgetConfig

ALL_COST_DIMENSIONS = (
    
    "principal_id",
    
    "project_id",
    "workspace_id",
    "agent_id",
    "workload_id",
    "task_id",
    "task_type",
    "business_task_id",
    "runtime_execution_id",
    "attribution_status",
)


@dataclass
class _CostAccumulator:
    dimensions: CostDimensions
    event_count: int = 0
    storage: float = 0.0
    index: float = 0.0
    model: float = 0.0
    bytes: int = 0
    tokens: int = 0
    index_source_bytes: int = 0
    rebuild_bytes: int = 0
    rebuild_items: int = 0


class LocalCostLedger:
    def __init__(self, path: Path, *, catalog: object | None = None) -> None:
        self.path = Path(path)
        self.catalog = catalog
        self._lock = threading.RLock()
        self._entries: list[CostLedgerEntry] | None = None
        self._by_entry_id: dict[str, CostLedgerEntry] | None = None

    def append(self, entry: CostLedgerEntry) -> CostLedgerEntry:
        with self._lock:
            existing = self._entry(entry.entry_id)
            if existing is not None:
                return existing
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    entry.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n")
                handle.flush()
            fsync_directory(self.path.parent)
            if self._entries is not None:
                self._entries.append(entry)
                if self._by_entry_id is not None:
                    self._by_entry_id[entry.entry_id] = entry
            return entry

    def record_storage_event(
        self,
        event: StorageLifecycleEvent,
        *,
        manifest: StateObjectManifest | None = None,
    ) -> CostLedgerEntry:
        selected = manifest or self._manifest(event.object_id)
        dimensions = self._dimensions(selected, event.metadata)
        metadata = dict(event.metadata)
        if selected is not None:
            metadata.setdefault(
                "retention_rule_id", selected.retention_rule_id)
            metadata.setdefault(
                "rebuildability", selected.rebuildable)
        return self.append(CostLedgerEntry(
            category=CostCategory.STORAGE,
            dimensions=dimensions,
            amount_usd=event.cost,
            bytes=event.size_bytes,
            at=event.created_at,
            source_system=(
                selected.source_system
                if selected is not None else "storage-lifecycle"
            ),
            object_id=event.object_id,
            metadata={
                **metadata,
                "event_type": str(getattr(
                    event.event_type, "value", event.event_type)),
            },
        ))

    def record_index_cost(
        self,
        *,
        object_id: str,
        source_bytes: int,
        rebuilt_bytes: int,
        rebuilt_items: int = 0,
        amount_usd: float = 0.0,
        dimensions: CostDimensions | None = None,
        manifest: StateObjectManifest | None = None,
        source_system: str = "index-runtime",
    ) -> CostLedgerEntry:
        selected = manifest or self._manifest(object_id)
        return self.append(CostLedgerEntry(
            category=CostCategory.INDEX,
            dimensions=dimensions or self._dimensions(selected, {}),
            amount_usd=amount_usd,
            bytes=max(0, int(source_bytes)),
            rebuild_bytes=max(0, int(rebuilt_bytes)),
            rebuild_items=max(0, int(rebuilt_items)),
            source_system=(
                selected.source_system
                if selected is not None else source_system
            ),
            object_id=object_id,
        ))

    def record_model_usage(
        self,
        *,
        tokens: int,
        amount_usd: float,
        dimensions: CostDimensions,
        source_system: str = "model-runtime",
        object_id: str = "",
        entry_id: str = "",
        attempt_id: str = "",
        call_id: str = "",
        usage_known: bool = True,
        metadata: Mapping[str, object] | None = None,
    ) -> CostLedgerEntry:
        selected_metadata = dict(metadata or {})
        selected_metadata["usage_known"] = bool(usage_known)
        return self.append(CostLedgerEntry(
            category=CostCategory.MODEL,
            dimensions=dimensions,
            amount_usd=amount_usd,
            tokens=max(0, int(tokens)),
            source_system=source_system,
            object_id=object_id,
            entry_id=entry_id,
            attempt_id=attempt_id,
            call_id=call_id,
            metadata=selected_metadata,
        ))

    def ingest_storage_events(
        self,
        events: Iterable[StorageLifecycleEvent],
    ) -> tuple[CostLedgerEntry, ...]:
        return tuple(
            self.record_storage_event(event)
            for event in events
        )

    def rollup(
        self,
        *,
        group_by: Sequence[str] = ALL_COST_DIMENSIONS,
        filters: CostDimensions | None = None,
    ) -> CostRollupReport:
        selected_group_by = tuple(group_by)
        invalid = set(selected_group_by) - set(ALL_COST_DIMENSIONS)
        if invalid:
            raise ValueError(
                "未知 Cost dimension: " + ", ".join(sorted(invalid)))
        grouped: dict[tuple[str, ...], _CostAccumulator] = {}
        for entry in self.entries():
            if filters is not None and not self._matches(
                entry.dimensions, filters):
                continue
            key = entry.dimensions.key(selected_group_by)
            values = grouped.setdefault(
                key,
                _CostAccumulator(
                    dimensions=CostDimensions(**dict(zip(
                        selected_group_by, key))),
                ),
            )
            values.event_count += 1
            if entry.category is CostCategory.STORAGE:
                values.storage += entry.amount_usd
            elif entry.category is CostCategory.INDEX:
                values.index += entry.amount_usd
            else:
                values.model += entry.amount_usd
            values.bytes += entry.bytes
            values.tokens += entry.tokens
            if entry.category is CostCategory.INDEX:
                values.index_source_bytes += entry.bytes
            values.rebuild_bytes += entry.rebuild_bytes
            values.rebuild_items += entry.rebuild_items
        aggregates = tuple(
            CostAggregate(
                dimensions=values.dimensions,
                event_count=values.event_count,
                storage_cost_usd=round(values.storage, 8),
                index_cost_usd=round(values.index, 8),
                model_cost_usd=round(values.model, 8),
                bytes=values.bytes,
                tokens=values.tokens,
                index_source_bytes=values.index_source_bytes,
                rebuild_bytes=values.rebuild_bytes,
                rebuild_items=values.rebuild_items,
            )
            for values in sorted(
                grouped.values(),
                key=lambda item: item.dimensions.key(selected_group_by),
            )
        )
        return CostRollupReport(
            generated_at=time.time(),
            group_by=selected_group_by,
            aggregates=aggregates,
        )

    def entries(self) -> tuple[CostLedgerEntry, ...]:
        with self._lock:
            if self._entries is None:
                self._entries = list(self._load())
                self._by_entry_id = {
                    entry.entry_id: entry for entry in self._entries
                }
            return tuple(self._entries)

    def get(self, entry_id: str) -> CostLedgerEntry | None:
        with self._lock:
            return self._entry(str(entry_id or "").strip())

    def _entry(self, entry_id: str) -> CostLedgerEntry | None:
        if not entry_id:
            return None
        if self._entries is None:
            self.entries()
        return (
            self._by_entry_id.get(entry_id)
            if self._by_entry_id is not None else None
        )

    def _load(self) -> Iterable[CostLedgerEntry]:
        if not self.path.is_file():
            return ()
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return ()
        output: list[CostLedgerEntry] = []
        for line in lines:
            try:
                raw = json.loads(line)
                if isinstance(raw, Mapping):
                    output.append(CostLedgerEntry.from_dict(raw))
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
        return tuple(output)

    def _manifest(self, object_id: str) -> StateObjectManifest | None:
        get = getattr(self.catalog, "get", None)
        if not callable(get):
            return None
        value = get(object_id)
        return value if isinstance(value, StateObjectManifest) else None

    @staticmethod
    def _dimensions(
        manifest: StateObjectManifest | None,
        metadata: Mapping[str, object],
    ) -> CostDimensions:
        if manifest is not None:
            return CostDimensions(
                principal_id=manifest.principal_id,
                
                project_id=manifest.project_id,
                workspace_id=manifest.workspace_id,
                agent_id=manifest.agent_id,
                workload_id=str(
                    manifest.metadata.get("workload_id") or ""),
                task_id=manifest.task_id,
                task_type=str(manifest.metadata.get("task_type") or ""),
                business_task_id=manifest.task_id,
                runtime_execution_id=str(
                    manifest.metadata.get("runtime_execution_id") or ""),
                attribution_status=(
                    "attributed" if manifest.task_id else "unattributed"),
            )
        return CostDimensions(
            principal_id=str(metadata.get("principal_id") or ""),
            project_id=str(metadata.get("project_id") or ""),
            workspace_id=str(metadata.get("workspace_id") or ""),
            agent_id=str(metadata.get("agent_id") or ""),
            workload_id=str(metadata.get("workload_id") or ""),
            task_id=str(metadata.get("task_id") or ""),
            task_type=str(metadata.get("task_type") or ""),
            business_task_id=str(metadata.get("business_task_id") or ""),
            runtime_execution_id=str(
                metadata.get("runtime_execution_id") or ""),
            attribution_status=str(
                metadata.get("attribution_status") or "unattributed"),
        )

    @staticmethod
    def _matches(
        actual: CostDimensions,
        expected: CostDimensions,
    ) -> bool:
        return all(
            not value or value == str(getattr(actual, name) or "")
            for name, value in expected.to_dict().items()
        )


def build_token_budget_report(
    records: Sequence[TokenUsageRecord],
    config: TokenBudgetConfig,
    *,
    now: float | None = None,
) -> TokenBudgetReport:
    """Aggregate token usage by task, agent and rolling/window budgets."""
    values = tuple(records)
    timestamp = time.time() if now is None else float(now)
    total_tokens = sum(item.total_tokens for item in values)
    input_tokens = sum(item.input_tokens for item in values)
    output_tokens = sum(item.output_tokens for item in values)
    cache_read = sum(item.cache_read_tokens for item in values)
    cache_creation = sum(item.cache_creation_tokens for item in values)
    cost = round(sum(item.cost_usd for item in values), 9)
    tasks = _token_buckets(
        values, "task", "task_id", config.task_budget_tokens)
    agents = _token_buckets(
        values, "agent", "agent_id", config.agent_budget_tokens)
    alerts: list[TokenBudgetAlert] = []
    windows: list[TokenWindowUsage] = []
    for window in config.windows:
        cutoff = timestamp - window.seconds
        selected = [
            item for item in values
            if cutoff <= item.timestamp <= timestamp
        ]
        budget = window.budget_tokens or config.window_budget_tokens
        total = sum(item.total_tokens for item in selected)
        attempt_count = len(selected)
        usage = TokenWindowUsage(
            name=window.name,
            seconds=window.seconds,
            attempts=attempt_count,
            input_tokens=sum(item.input_tokens for item in selected),
            output_tokens=sum(item.output_tokens for item in selected),
            cache_read_tokens=sum(
                item.cache_read_tokens for item in selected),
            cache_creation_tokens=sum(
                item.cache_creation_tokens for item in selected),
            total_tokens=total,
            cost_usd=round(sum(item.cost_usd for item in selected), 9),
            budget_tokens=budget,
            utilization=(round(total / budget, 6) if budget > 0 else None),
            status="untracked",
        )
        if config.enabled and budget > 0:
            ratio = total / budget
            status = "ok"
            if ratio >= config.critical_ratio:
                status = "critical"
                alerts.append(TokenBudgetAlert(
                    code=f"token_budget_window_{window.name}_critical",
                    severity="critical",
                    scope="window",
                    key=window.name,
                    message=(
                        f"{window.name} token 消耗 {total} 达到预算 "
                        f"{budget} 的 {ratio:.1%}"),
                    current=float(total),
                    threshold=float(budget),
                    ratio=round(ratio, 4),
                    window_seconds=window.seconds,
                ))
            elif ratio >= config.warning_ratio:
                status = "warning"
                alerts.append(TokenBudgetAlert(
                    code=f"token_budget_window_{window.name}_warning",
                    severity="warning",
                    scope="window",
                    key=window.name,
                    message=(
                        f"{window.name} token 消耗 {total} 接近预算 "
                        f"{budget} 的 {ratio:.1%}"),
                    current=float(total),
                    threshold=float(budget),
                    ratio=round(ratio, 4),
                    window_seconds=window.seconds,
                ))
            usage = replace(usage, status=status)
        windows.append(usage)
    if config.enabled:
        alerts.extend(_bucket_alerts("task", tasks, config))
        alerts.extend(_bucket_alerts("agent", agents, config))
        rate_alert = _token_rate_spike_alert(values, config, timestamp)
        if rate_alert is not None:
            alerts.append(rate_alert)
    return TokenBudgetReport(
        generated_at=timestamp,
        total_tokens=total_tokens,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        cost_usd=cost,
        attempts=len(values),
        windows=tuple(windows),
        tasks=tasks,
        agents=agents,
        alerts=tuple(alerts),
        metadata={
            "enabled": config.enabled,
            "warning_ratio": config.warning_ratio,
            "critical_ratio": config.critical_ratio,
            "rate_window_seconds": config.rate_window_seconds,
            "baseline_window_seconds": config.baseline_window_seconds,
            "rate_spike_multiplier": config.rate_spike_multiplier,
            "rate_spike_min_tokens": config.rate_spike_min_tokens,
        },
    )


def _token_buckets(
    records: Sequence[TokenUsageRecord],
    dimension: str,
    attribute: str,
    budget_tokens: int,
) -> tuple[TokenUsageBucket, ...]:
    grouped: dict[str, list[TokenUsageRecord]] = {}
    for record in records:
        key = str(getattr(record, attribute, "") or "").strip() or "unknown"
        grouped.setdefault(key, []).append(record)
    buckets = []
    for key, items in sorted(grouped.items()):
        total = sum(item.total_tokens for item in items)
        buckets.append(TokenUsageBucket(
            dimension=dimension,
            key=key,
            attempts=len(items),
            input_tokens=sum(item.input_tokens for item in items),
            output_tokens=sum(item.output_tokens for item in items),
            cache_read_tokens=sum(
                item.cache_read_tokens for item in items),
            cache_creation_tokens=sum(
                item.cache_creation_tokens for item in items),
            total_tokens=total,
            cost_usd=round(sum(item.cost_usd for item in items), 9),
            budget_tokens=budget_tokens,
            utilization=(
                round(total / budget_tokens, 6)
                if budget_tokens > 0 else None
            ),
        ))
    buckets.sort(key=lambda item: (-item.total_tokens, item.key))
    return tuple(buckets)


def _bucket_alerts(
    scope: str,
    buckets: Sequence[TokenUsageBucket],
    config: TokenBudgetConfig,
) -> tuple[TokenBudgetAlert, ...]:
    alerts: list[TokenBudgetAlert] = []
    for bucket in buckets:
        if bucket.budget_tokens <= 0 or bucket.total_tokens <= 0:
            continue
        ratio = bucket.total_tokens / bucket.budget_tokens
        if ratio >= config.critical_ratio:
            severity = "critical"
        elif ratio >= config.warning_ratio:
            severity = "warning"
        else:
            continue
        label = "任务" if scope == "task" else "Agent"
        verb = "达到" if severity == "critical" else "接近"
        alerts.append(TokenBudgetAlert(
            code=f"token_budget_{scope}_{severity}",
            severity=severity,
            scope=scope,
            key=bucket.key,
            message=(
                f"{label} {bucket.key} token 消耗 {bucket.total_tokens} "
                f"{verb}预算 {bucket.budget_tokens} 的 {ratio:.1%}"),
            current=float(bucket.total_tokens),
            threshold=float(bucket.budget_tokens),
            ratio=round(ratio, 4),
        ))
    return tuple(alerts)


def _token_rate_spike_alert(
    records: Sequence[TokenUsageRecord],
    config: TokenBudgetConfig,
    now: float,
) -> TokenBudgetAlert | None:
    recent_start = now - config.rate_window_seconds
    baseline_start = recent_start - config.baseline_window_seconds
    recent = sum(
        item.total_tokens for item in records
        if recent_start <= item.timestamp <= now
    )
    baseline = sum(
        item.total_tokens for item in records
        if baseline_start <= item.timestamp < recent_start
    )
    if (
        recent < config.rate_spike_min_tokens
        or baseline <= 0
        or config.rate_window_seconds <= 0
        or config.baseline_window_seconds <= 0
    ):
        return None
    current_rate = recent / config.rate_window_seconds
    baseline_rate = baseline / config.baseline_window_seconds
    if baseline_rate <= 0:
        return None
    ratio = current_rate / baseline_rate
    if ratio < config.rate_spike_multiplier:
        return None
    severity = (
        "critical"
        if ratio >= config.rate_spike_multiplier * 2.0 else "warning"
    )
    return TokenBudgetAlert(
        code="token_rate_spike",
        severity=severity,
        scope="rate",
        key="global",
        message=(
            f"token 消耗速率异常升高：近 {config.rate_window_seconds:g}s "
            f"{current_rate:.2f} tok/s，是基线 "
            f"{baseline_rate:.2f} tok/s 的 {ratio:.1f}x"),
        current=round(current_rate, 4),
        threshold=round(
            baseline_rate * config.rate_spike_multiplier, 4),
        ratio=round(ratio, 4),
        window_seconds=config.rate_window_seconds,
    )


def token_usage_records_from_events(
    events: Iterable[EventEnvelope],
    *,
    run_id: str = "",
) -> tuple[TokenUsageRecord, ...]:
    """Convert persisted model-attempt events into token usage records."""
    items = list(events)
    run_task_id = ""
    run_agent_id = ""
    run_task_type = ""
    for event in items:
        if event.name != "run_started":
            continue
        payload = event.payload
        run_task_id = str(
            payload.get("task_id")
            or payload.get("business_task_id")
            or "")
        application = payload.get("application")
        if isinstance(application, Mapping):
            metadata = application.get("metadata")
            if isinstance(metadata, Mapping):
                run_agent_id = run_agent_id or str(
                    metadata.get("agent_id") or "")
                run_task_type = run_task_type or str(
                    metadata.get("task_type")
                    or metadata.get("task_family")
                    or "")
        workflow = payload.get("workflow")
        if isinstance(workflow, Mapping):
            run_task_type = run_task_type or str(
                workflow.get("task_type") or "")
        break
    records: list[TokenUsageRecord] = []
    for event in items:
        if event.name != "llm_attempt_completed":
            continue
        payload = event.payload
        input_tokens = _payload_int(payload.get("input_tokens"))
        output_tokens = _payload_int(payload.get("output_tokens"))
        cache_read = _payload_int(payload.get("cache_read_tokens"))
        cache_creation = _payload_int(payload.get("cache_creation_tokens"))
        total = _payload_int(payload.get("total_tokens"))
        if total <= 0:
            total = input_tokens + output_tokens
        finished = _payload_float(payload.get("finished_at"))
        timestamp = (
            finished
            or float(event.source_timestamp or 0.0)
            or float(event.timestamp or 0.0)
        )
        usage_source = str(payload.get("usage_source") or "").strip().lower()
        usage_known = usage_source not in {
            "missing", "unknown", "unavailable",
        }
        records.append(TokenUsageRecord(
            timestamp=timestamp,
            task_id=str(
                payload.get("task_id")
                or payload.get("business_task_id")
                or run_task_id
                or run_id
                or "unknown"),
            agent_id=str(
                payload.get("agent_id")
                or run_agent_id
                or "unknown"),
            task_type=str(
                payload.get("task_type")
                or payload.get("task_family")
                or run_task_type
                or "unknown"),
            provider=str(payload.get("provider") or "unknown"),
            model=str(
                payload.get("model")
                or payload.get("requested_model")
                or "unknown"),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            total_tokens=total,
            cost_usd=_payload_float(payload.get("actual_cost_usd")),
            usage_known=usage_known,
        ))
    return tuple(records)


def _payload_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    try:
        return max(0, int(str(value or 0)))
    except (TypeError, ValueError):
        return 0


def _payload_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    try:
        return max(0.0, float(str(value or 0.0)))
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "ALL_COST_DIMENSIONS",
    "LocalCostLedger",
    "build_token_budget_report",
    "token_usage_records_from_events",
]
