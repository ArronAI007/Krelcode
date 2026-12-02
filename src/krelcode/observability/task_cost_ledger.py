"""Append-only, execution-settled task cost entries."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Mapping, Protocol

from ..contracts.task_observability import TaskCostComponent, TaskCostEntry
from ..contracts.tool import ToolExecutionRuntime
from ..contracts.tool_execution import ToolExecutionResult
from ..core.durable_files import fsync_directory


class TaskCostLedgerPort(Protocol):
    def record_tool_execution(
        self,
        *,
        business_task_id: str,
        runtime_execution_id: str,
        tool_call_id: str,
        tool_name: str,
        result: ToolExecutionResult,
    ) -> tuple[TaskCostEntry, ...]: ...

    def entries(
        self,
        *,
        business_task_id: str = "",
        runtime_execution_id: str = "",
    ) -> tuple[TaskCostEntry, ...]: ...


class LocalTaskCostLedger:
    """Durable Task tool/runtime settlement records.

    Model costs deliberately do not live here. Gateway attempts remain the
    primary model ledger; this file records only actual tool/environment
    execution outcomes.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._entries: list[TaskCostEntry] | None = None
        self._by_id: dict[str, TaskCostEntry] | None = None

    def record_tool_execution(
        self,
        *,
        business_task_id: str,
        runtime_execution_id: str,
        tool_call_id: str,
        tool_name: str,
        result: ToolExecutionResult,
    ) -> tuple[TaskCostEntry, ...]:
        """Settle cost after a real execution result exists.

        A model's requested tool call never calls this method. The caller must
        pass the result returned by the execution runtime.
        """

        task_key = (
            str(business_task_id or "").strip()
            or str(runtime_execution_id or "").strip()
        )
        source = str(tool_call_id or "").strip()
        if not task_key or not source:
            return ()
        cost = dict(result.cost)
        amount, known = _cost_amount(cost)
        component = (
            TaskCostComponent.MCP
            if result.runtime is ToolExecutionRuntime.MCP
            else TaskCostComponent.TOOL
        )
        entries = [self._append(TaskCostEntry(
            task_id=task_key,
            business_task_id=str(business_task_id or "").strip(),
            runtime_execution_id=str(
                runtime_execution_id or "").strip(),
            attribution_status=(
                "attributed" if business_task_id else "unattributed"),
            component=component,
            source_id=source,
            cost_usd=amount,
            usage_known=known,
            execution_completed=True,
            occurred_at=result.ended_at or time.time(),
            metadata={
                "tool_name": str(tool_name or ""),
                "execution_runtime": result.runtime.value,
                "status": str(getattr(result.status, "value", result.status)),
                "is_error": result.is_error,
                "cost_fields": sorted(cost),
            },
        ))]
        environment_cost = cost.get("environment_cost_usd")
        if isinstance(environment_cost, (int, float)):
            entries.append(self._append(TaskCostEntry(
                task_id=task_key,
                business_task_id=str(business_task_id or "").strip(),
                runtime_execution_id=str(
                    runtime_execution_id or "").strip(),
                attribution_status=(
                    "attributed" if business_task_id else "unattributed"),
                component=TaskCostComponent.ENVIRONMENT,
                source_id=f"{source}:environment",
                cost_usd=max(0.0, float(environment_cost)),
                usage_known=True,
                execution_completed=True,
                occurred_at=result.ended_at or time.time(),
                metadata={
                    "tool_name": str(tool_name or ""),
                    "execution_runtime": result.runtime.value,
                },
            )))
        return tuple(entries)

    def entries(
        self,
        *,
        business_task_id: str = "",
        runtime_execution_id: str = "",
    ) -> tuple[TaskCostEntry, ...]:
        with self._lock:
            if self._entries is None:
                self._entries = list(self._load())
                self._by_id = {
                    _entry_key(entry): entry for entry in self._entries
                }
            return tuple(
                entry for entry in self._entries
                if (
                    not business_task_id
                    or entry.business_task_id == business_task_id
                )
                and (
                    not runtime_execution_id
                    or entry.runtime_execution_id == runtime_execution_id
                )
            )

    def _append(self, entry: TaskCostEntry) -> TaskCostEntry:
        with self._lock:
            if self._entries is None:
                self.entries()
            key = _entry_key(entry)
            existing = (
                self._by_id.get(key)
                if self._by_id is not None else None
            )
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
            if self._by_id is not None:
                self._by_id[key] = entry
            return entry

    def _load(self) -> tuple[TaskCostEntry, ...]:
        if not self.path.is_file():
            return ()
        output: list[TaskCostEntry] = []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return ()
        for line in lines:
            try:
                raw = json.loads(line)
                if not isinstance(raw, Mapping):
                    continue
                output.append(TaskCostEntry(
                    task_id=str(raw.get("task_id") or ""),
                    business_task_id=str(
                        raw.get("business_task_id") or ""),
                    runtime_execution_id=str(
                        raw.get("runtime_execution_id") or ""),
                    attribution_status=str(
                        raw.get("attribution_status") or "unattributed"),
                    component=str(raw.get("component") or "tool"),
                    source_id=str(raw.get("source_id") or ""),
                    cost_usd=float(str(raw.get("cost_usd") or 0.0)),
                    usage_known=bool(raw.get("usage_known", False)),
                    execution_completed=bool(
                        raw.get("execution_completed", True)),
                    occurred_at=float(str(raw.get("occurred_at") or 0.0)),
                    metadata=(
                        dict(raw.get("metadata") or {})
                        if isinstance(raw.get("metadata"), Mapping) else {}
                    ),
                ))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        return tuple(output)


def _cost_amount(cost: Mapping[str, object]) -> tuple[float, bool]:
    known = bool(cost.get(
        "usage_known",
        cost.get("known", False),
    ))
    raw_amount = cost.get(
        "amount_usd",
        cost.get("cost_usd", cost.get("total_cost_usd", 0.0)),
    )
    try:
        amount = max(0.0, float(str(raw_amount or 0.0)))
    except (TypeError, ValueError):
        return 0.0, False
    return (amount, True) if known else (0.0, False)


def _entry_key(entry: TaskCostEntry) -> str:
    return "|".join((
        entry.business_task_id or entry.runtime_execution_id,
        str(entry.component),
        entry.source_id,
    ))


__all__ = [
    "LocalTaskCostLedger",
    "TaskCostLedgerPort",
]
