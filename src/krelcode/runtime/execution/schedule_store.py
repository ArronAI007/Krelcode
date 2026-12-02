"""Durable schedule definitions, occurrence claims and cursors."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping

from ...contracts.runtime import TaskPriority, TaskSubmission
from ...contracts.scheduling import (
    ScheduleDefinition,
    ScheduleOccurrence,
    ScheduleOccurrenceStatus,
)
from .task_state_store import task_from_mapping, task_to_mapping


class ScheduleStoreError(RuntimeError):
    pass


class ScheduleStoreCorrupt(ScheduleStoreError):
    pass


class LocalScheduleStore:
    VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._definitions: dict[str, ScheduleDefinition] = {}
        self._occurrences: dict[str, ScheduleOccurrence] = {}
        self._cursors: dict[str, float] = {}
        self._claim_conflicts: dict[str, int] = {}
        self._load()

    def upsert_definition(
        self,
        definition: ScheduleDefinition,
    ) -> ScheduleDefinition:
        with self._serialized():
            self._definitions[definition.schedule_id] = definition
            self._save()
            return definition

    def get_definition(
        self,
        schedule_id: str,
    ) -> ScheduleDefinition | None:
        with self._serialized():
            return self._definitions.get(str(schedule_id or ""))

    def list_definitions(self) -> tuple[ScheduleDefinition, ...]:
        with self._serialized():
            return tuple(sorted(
                self._definitions.values(),
                key=lambda item: item.schedule_id,
            ))

    def ensure_occurrence(
        self,
        occurrence: ScheduleOccurrence,
    ) -> ScheduleOccurrence:
        with self._serialized():
            existing = self._occurrences.get(occurrence.occurrence_id)
            if existing is not None:
                return existing
            self._occurrences[occurrence.occurrence_id] = occurrence
            self._save()
            return occurrence

    def claim(
        self,
        schedule_id: str,
        occurrence_id: str,
        *,
        claim_id: str,
        now: float | None = None,
    ) -> ScheduleOccurrence | None:
        with self._serialized():
            occurrence = self._occurrences.get(occurrence_id)
            if occurrence is None:
                return None
            status = ScheduleOccurrenceStatus(occurrence.status)
            if status is ScheduleOccurrenceStatus.PENDING:
                claimed = _replace_occurrence(
                    occurrence,
                    status=ScheduleOccurrenceStatus.CLAIMED,
                    claim_id=claim_id,
                    claimed_at=time.time() if now is None else now,
                )
                self._occurrences[occurrence_id] = claimed
                self._save()
                return claimed
            if (
                status is ScheduleOccurrenceStatus.CLAIMED
                and occurrence.claim_id == claim_id
            ):
                return occurrence
            if status is ScheduleOccurrenceStatus.CLAIMED:
                self._claim_conflicts[schedule_id] = (
                    self._claim_conflicts.get(schedule_id, 0) + 1)
                self._save()
            return None

    def mark_dispatched(
        self,
        occurrence_id: str,
        *,
        task_id: str,
        dispatched_at: float | None = None,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.DISPATCHED,
            dispatched_at=(
                time.time() if dispatched_at is None else dispatched_at),
            task_id=task_id,
        )

    def mark_completed(
        self,
        occurrence_id: str,
        *,
        completed_at: float | None = None,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.COMPLETED,
            completed_at=(
                time.time() if completed_at is None else completed_at),
        )

    def mark_skipped(
        self,
        occurrence_id: str,
        *,
        reason: str,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.SKIPPED,
            reason=reason,
        )

    def mark_failed(
        self,
        occurrence_id: str,
        *,
        reason: str,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.FAILED,
            reason=reason,
        )

    def mark_replaced(
        self,
        occurrence_id: str,
        *,
        replaced_by_id: str,
        reason: str = "coalesced into newer occurrence",
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.REPLACED,
            replaced_by_id=replaced_by_id,
            reason=reason,
        )

    def mark_prompt_required(
        self,
        occurrence_id: str,
        *,
        reason: str,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.PROMPT_REQUIRED,
            reason=reason,
        )

    def resolve_prompt(
        self,
        occurrence_id: str,
        action: str,
    ) -> ScheduleOccurrence:
        resolved = str(action or "").strip().lower()
        current = self.get_occurrence(occurrence_id)
        if current is None:
            raise KeyError(f"未知 occurrence: {occurrence_id}")
        metadata = {
            **dict(current.metadata),
            "misfire_prompt_resolved": True,
            "misfire_prompt_action": resolved,
        }
        if resolved in {"run", "resume", "approve"}:
            return self._transition(
                occurrence_id,
                ScheduleOccurrenceStatus.PENDING,
                reason="misfire prompt approved",
                metadata=metadata,
            )
        if resolved in {"skip", "cancel", "deny"}:
            return self._transition(
                occurrence_id,
                ScheduleOccurrenceStatus.SKIPPED,
                reason="misfire prompt skipped",
                metadata=metadata,
            )
        raise ValueError(f"未知 schedule prompt action: {action}")

    def get_occurrence(
        self,
        occurrence_id: str,
    ) -> ScheduleOccurrence | None:
        with self._serialized():
            return self._occurrences.get(str(occurrence_id or ""))

    def list_occurrences(
        self,
        schedule_id: str = "",
    ) -> tuple[ScheduleOccurrence, ...]:
        with self._serialized():
            return tuple(sorted(
                (
                    item for item in self._occurrences.values()
                    if not schedule_id or item.schedule_id == schedule_id
                ),
                key=lambda item: (
                    item.scheduled_for_utc,
                    item.occurrence_id,
                ),
            ))

    def cursor(self, schedule_id: str) -> float:
        with self._serialized():
            return self._cursors.get(schedule_id, 0.0)

    def set_cursor(self, schedule_id: str, cursor: float) -> None:
        with self._serialized():
            self._cursors[schedule_id] = float(cursor)
            self._save()

    def claim_conflicts(self, schedule_id: str) -> int:
        with self._serialized():
            return self._claim_conflicts.get(schedule_id, 0)

    def _transition(
        self,
        occurrence_id: str,
        status: ScheduleOccurrenceStatus,
        **changes: object,
    ) -> ScheduleOccurrence:
        with self._serialized():
            current = self._occurrences.get(occurrence_id)
            if current is None:
                raise KeyError(f"未知 occurrence: {occurrence_id}")
            updated = _replace_occurrence(
                current, status=status, **changes)
            self._occurrences[occurrence_id] = updated
            self._save()
            return updated

    @contextmanager
    def _serialized(self) -> Iterator[None]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            descriptor = os.open(
                lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                try:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                except (ImportError, OSError):
                    pass
                self._load()
                yield
            finally:
                try:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                os.close(descriptor)

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise ScheduleStoreCorrupt(
                f"读取 Schedule Store 失败: {exc}") from exc
        if not isinstance(raw, Mapping) or raw.get("version") != self.VERSION:
            raise ScheduleStoreCorrupt("Schedule Store 版本不兼容")
        definitions = raw.get("definitions")
        occurrences = raw.get("occurrences")
        cursors = raw.get("cursors")
        conflicts = raw.get("claim_conflicts")
        self._definitions = {}
        if isinstance(definitions, list):
            for item in definitions:
                if not isinstance(item, Mapping):
                    continue
                self._definitions[str(item.get("schedule_id") or "")] = (
                    _definition_from_mapping(item))
        self._occurrences = {}
        if isinstance(occurrences, list):
            for item in occurrences:
                if not isinstance(item, Mapping):
                    continue
                occurrence = ScheduleOccurrence.from_mapping(item)
                self._occurrences[occurrence.occurrence_id] = occurrence
        self._cursors = {
            str(key): float(str(value))
            for key, value in (
                cursors.items() if isinstance(cursors, Mapping) else ()
            )
        }
        self._claim_conflicts = {
            str(key): max(0, int(str(value)))
            for key, value in (
                conflicts.items() if isinstance(conflicts, Mapping) else ()
            )
        }

    def _save(self) -> None:
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": self.VERSION,
                    "definitions": [
                        _definition_to_mapping(item)
                        for item in sorted(
                            self._definitions.values(),
                            key=lambda value: value.schedule_id,
                        )
                    ],
                    "occurrences": [
                        item.to_dict()
                        for item in sorted(
                            self._occurrences.values(),
                            key=lambda value: (
                                value.scheduled_for_utc,
                                value.occurrence_id,
                            ),
                        )
                    ],
                    "cursors": dict(sorted(self._cursors.items())),
                    "claim_conflicts": dict(
                        sorted(self._claim_conflicts.items())),
                    "updated_at": time.time(),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, self.path)


def _replace_occurrence(
    occurrence: ScheduleOccurrence,
    **changes: object,
) -> ScheduleOccurrence:
    value = occurrence.to_dict()
    value.update(changes)
    return ScheduleOccurrence.from_mapping(value)


def _definition_to_mapping(
    definition: ScheduleDefinition,
) -> dict[str, object]:
    submission = definition.submission
    return {
        **definition.to_dict(),
        "submission": {
            "name": submission.name,
            "task": task_to_mapping(submission.task),
            "acceptance_ref": submission.acceptance_ref.to_dict(),
            "not_before": submission.not_before,
            "priority": TaskPriority(submission.priority).value,
            "selection": submission.selection.to_dict(),
            "session_id": submission.session_id,
            "resume_on_restart": submission.resume_on_restart,
            "metadata": dict(submission.metadata),
        },
    }


def _definition_from_mapping(
    raw: Mapping[str, object],
) -> ScheduleDefinition:
    submission_raw = raw.get("submission")
    if not isinstance(submission_raw, Mapping):
        raise ScheduleStoreCorrupt("Schedule submission 缺失")
    task_raw = submission_raw.get("task")
    if not isinstance(task_raw, Mapping):
        raise ScheduleStoreCorrupt("Schedule task template 缺失")
    acceptance_raw = submission_raw.get("acceptance_ref")
    if not isinstance(acceptance_raw, Mapping):
        raise ScheduleStoreCorrupt("Schedule acceptance_ref 缺失")
    submission_metadata_raw = submission_raw.get("metadata")
    definition_metadata_raw = raw.get("metadata")
    from ...contracts.runtime import (
        AcceptanceContractReference,
        TaskPriority,
        TaskSelectionConstraints,
    )
    task = task_from_mapping(task_raw)
    submission = TaskSubmission(
        name=str(submission_raw.get("name") or ""),
        task=task,
        acceptance_ref=AcceptanceContractReference.from_mapping(
            acceptance_raw),
        not_before=(
            float(str(submission_raw.get("not_before")))
            if submission_raw.get("not_before") is not None else None
        ),
        priority=TaskPriority(str(
            submission_raw.get("priority") or "normal")),
        selection=TaskSelectionConstraints.from_mapping(
            submission_raw.get("selection")),
        session_id=str(submission_raw.get("session_id") or ""),
        resume_on_restart=bool(
            submission_raw.get("resume_on_restart", False)),
        metadata=(
            dict(submission_metadata_raw)
            if isinstance(submission_metadata_raw, Mapping) else {}
        ),
    )
    return ScheduleDefinition(
        schedule_id=str(raw.get("schedule_id") or ""),
        name=str(raw.get("name") or ""),
        submission=submission,
        trigger_type=str(raw.get("trigger_type") or ""),
        enabled=bool(raw.get("enabled", True)),
        scheduled_at=(
            float(str(raw.get("scheduled_at")))
            if raw.get("scheduled_at") is not None else None
        ),
        fixed_rate_seconds=(
            float(str(raw.get("fixed_rate_seconds")))
            if raw.get("fixed_rate_seconds") is not None else None
        ),
        fixed_rate_basis=str(
            raw.get("fixed_rate_basis") or "scheduled_time"),
        cron_expression=str(raw.get("cron_expression") or ""),
        timezone=str(raw.get("timezone") or "UTC"),
        cron_dst_policy=str(raw.get("cron_dst_policy") or "once"),
        start_at=(
            float(str(raw.get("start_at")))
            if raw.get("start_at") is not None else None
        ),
        end_at=(
            float(str(raw.get("end_at")))
            if raw.get("end_at") is not None else None
        ),
        max_concurrency=int(str(raw.get("max_concurrency") or 1)),
        overlap_policy=str(raw.get("overlap_policy") or "queue"),
        misfire_policy=str(raw.get("misfire_policy") or "skip"),
        misfire_grace_seconds=float(
            str(raw.get("misfire_grace_seconds") or 60.0)),
        max_catch_up_runs=int(
            str(raw.get("max_catch_up_runs") or 100)),
        max_dispatches_per_cycle=int(
            str(raw.get("max_dispatches_per_cycle") or 20)),
        max_triggers_per_minute=int(
            str(raw.get("max_triggers_per_minute") or 60)),
        metadata=(
            dict(definition_metadata_raw)
            if isinstance(definition_metadata_raw, Mapping) else {}
        ),
    )


__all__ = [
    "LocalScheduleStore",
    "ScheduleStoreCorrupt",
    "ScheduleStoreError",
]
