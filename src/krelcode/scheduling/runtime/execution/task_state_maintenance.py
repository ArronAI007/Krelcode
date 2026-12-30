"""Inspection and quarantine of persisted task state.

Task state written by an older release can fail re-validation on load: the
durable records embed a frozen ``AgentContract`` whose hash depends on contract
semantics that later releases changed. That is intentional fail-closed behaviour
— the runtime refuses to resume work whose contract it cannot re-prove — but an
upgrade then needs a *supported* way to inspect and retire the stale records.

This module is that path. It never mutates valid records, never resumes work and
never touches session history or memory:

* :func:`inspect_task_state` reports which task records the current build can and
  cannot read (used by ``krelcode doctor``);
* :func:`migrate_task_state` makes an identity-only migration durable (the
  loader already recomputes an outdated ``AgentContract`` hash in memory) and
  leaves a record-level audit marker;
* :func:`quarantine_task_state` moves only the unreadable records aside into a
  timestamped sibling directory so the next start is clean and the data remains
  recoverable by hand.

Both functions mirror the load rules of
:class:`~krelcode.scheduling.runtime.execution.partitioned_task_store.LocalPartitionedTaskStateStore`
so "doctor says readable" and "the runtime starts" cannot disagree.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping

from krelcode.contracts.agent_contract_migration import migrate_agent_contract
from krelcode.core.durable_files import atomic_write_text
from .partitioned_task_store import PARTITIONED_TASK_STATE_VERSION
from .task_state_codec import migrate_task_environment_contract_digest
from .task_state_store import state_from_mapping, task_from_mapping

__all__ = [
    "TaskStateInspection",
    "TaskStateIssue",
    "inspect_task_state",
    "migrate_task_state",
    "quarantine_task_state",
]


@dataclass(frozen=True)
class TaskStateIssue:
    """One persisted task record the current build cannot read."""

    task_id: str
    path: Path
    reason: str


@dataclass(frozen=True)
class TaskStateInspection:
    directory: Path
    total: int
    issues: tuple[TaskStateIssue, ...]
    migratable: tuple[str, ...] = ()

    @property
    def readable(self) -> int:
        return self.total - len(self.issues) - len(self.migratable)

    @property
    def ok(self) -> bool:
        return not self.issues

    def reason_summary(self, limit: int = 2) -> str:
        counts: dict[str, int] = {}
        for issue in self.issues:
            counts[issue.reason] = counts.get(issue.reason, 0) + 1
        items = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
        return "; ".join(f"{reason} ×{count}" for reason, count in items)


def _records(directory: Path) -> Iterator[Path]:
    for path in sorted(directory.glob("*/state.json")):
        if path.is_symlink():
            continue
        yield path


def _loadable(
    raw: Mapping[str, object],
) -> tuple[dict[str, object], tuple[str, ...]]:
    """Return (task mapping, migration reasons) or raise when unreadable."""
    task_raw = raw.get("task")
    if not isinstance(task_raw, Mapping):
        raise ValueError("task 缺失")
    normalized: dict[str, object] = dict(task_raw)
    contract = normalized.get("agent_contract")
    reasons: tuple[str, ...] = ()
    if isinstance(contract, Mapping):
        migration = migrate_agent_contract(contract)
        normalized["agent_contract"] = dict(migration.mapping)
        reasons = migration.reasons
    normalized, environment_reasons = (
        migrate_task_environment_contract_digest(normalized))
    reasons = (*reasons, *environment_reasons)
    task_from_mapping(normalized)
    state_from_mapping(raw.get("state"))
    return normalized, reasons


def _issue_for(path: Path) -> TaskStateIssue | None:
    """Return the reason ``path`` cannot be loaded, or ``None`` when readable."""
    task_id = path.parent.name
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        return TaskStateIssue(task_id, path, f"unreadable: {exc.__class__.__name__}")
    except json.JSONDecodeError:
        return TaskStateIssue(task_id, path, "invalid_json")
    if not isinstance(raw, Mapping):
        return TaskStateIssue(task_id, path, "not_an_object")
    try:
        version = int(str(raw.get("version") or 0))
    except (TypeError, ValueError):
        return TaskStateIssue(task_id, path, "invalid_version")
    if version != PARTITIONED_TASK_STATE_VERSION:
        return TaskStateIssue(task_id, path, f"unsupported_version={version}")
    try:
        task_mapping, _ = _loadable(raw)
        task = task_from_mapping(task_mapping)
        state = state_from_mapping(raw.get("state"))
    except (TypeError, ValueError, KeyError) as exc:
        return TaskStateIssue(task_id, path, f"invalid_content: {exc}")
    if task.task_id != state.task_id:
        return TaskStateIssue(task_id, path, "task_id_mismatch")
    return None


def inspect_task_state(directory: Path | str) -> TaskStateInspection:
    """Report which persisted task records the current build cannot read."""
    root = Path(directory)
    if not root.is_dir():
        return TaskStateInspection(root, 0, ())
    total = 0
    issues: list[TaskStateIssue] = []
    migratable: list[str] = []
    for path in _records(root):
        total += 1
        issue = _issue_for(path)
        if issue is not None:
            issues.append(issue)
            continue
        if _migration_reasons(path):
            migratable.append(path.parent.name)
    return TaskStateInspection(
        root, total, tuple(issues), tuple(migratable))


def _migration_reasons(path: Path) -> tuple[str, ...]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    if not isinstance(raw, Mapping):
        return ()
    try:
        _, reasons = _loadable(raw)
    except (TypeError, ValueError, KeyError):
        return ()
    return reasons


def migrate_task_state(
    directory: Path | str,
    *,
    stamp: str = "",
) -> tuple[str, ...]:
    """Persist the recomputed identity of migratable records in place.

    Loading already migrates in memory; this makes the change durable and
    auditable by writing the migrated ``state.json`` (atomic) with a
    record-level ``migrations`` marker. Unreadable records are left untouched —
    callers quarantine those.
    """
    root = Path(directory)
    migrated: list[str] = []
    for path in _records(root):
        reasons = _migration_reasons(path)
        if not reasons:
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        task_mapping, _ = _loadable(raw)
        updated = dict(raw)
        updated["task"] = task_mapping
        bookkeeping = updated.get("migrations")
        history = list(bookkeeping) if isinstance(bookkeeping, list) else []
        entry = {
            "at": stamp or time.strftime("%Y-%m-%dT%H:%M:%S"),
            "reasons": list(reasons),
        }
        if entry not in history:
            history.append(entry)
        updated["migrations"] = history
        atomic_write_text(path, json.dumps(updated, ensure_ascii=False, sort_keys=True))
        migrated.append(path.parent.name)
    return tuple(migrated)


def quarantine_task_state(
    directory: Path | str,
    *,
    stamp: str = "",
) -> tuple[str, ...]:
    """Move unreadable task records into ``<directory>.stale-<stamp>``.

    Returns the quarantined task ids. Valid records are untouched; an empty
    result means nothing needed to move.
    """
    inspection = inspect_task_state(directory)
    if inspection.ok:
        return ()
    root = Path(directory)
    label = stamp or time.strftime("%Y%m%d-%H%M%S")
    target = root.with_name(f"{root.name}.stale-{label}")
    target.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    for issue in inspection.issues:
        source = issue.path.parent
        destination = target / source.name
        if destination.exists():
            destination = target / f"{source.name}-{os.getpid()}"
        if not source.exists():
            continue
        source.rename(destination)
        moved.append(issue.task_id)
    return tuple(moved)
