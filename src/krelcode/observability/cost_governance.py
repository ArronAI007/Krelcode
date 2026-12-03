"""Append-only multi-dimensional storage, index and model cost ledger."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from ..contracts.cost_governance import (
    CostAggregate,
    CostCategory,
    CostDimensions,
    CostLedgerEntry,
    CostRollupReport,
)
from krelcode.contracts.state_objects import StateObjectManifest
from ..contracts.storage_lifecycle import StorageLifecycleEvent
from ..core.durable_files import fsync_directory

ALL_COST_DIMENSIONS = (
    "tenant_id",
    "principal_id",
    "organization_id",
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
                tenant_id=manifest.tenant_id,
                principal_id=manifest.principal_id,
                organization_id=str(
                    manifest.metadata.get("organization_id") or ""),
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
            tenant_id=str(metadata.get("tenant_id") or ""),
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


__all__ = ["ALL_COST_DIMENSIONS", "LocalCostLedger"]
