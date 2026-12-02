"""Durable schedule definitions, occurrence claims and cursors."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping
from uuid import uuid4

from ...contracts.runtime import TaskPriority, TaskSubmission
from ...contracts.scheduling import (
    ScheduleDefinition,
    ScheduleFenceConflict,
    ScheduleLease,
    ScheduleLeaseConflict,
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
        self._cursor_fences: dict[str, tuple[int, str]] = {}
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
        dispatcher_epoch: int = 0,
        fence_token: str = "",
        reclaim_unbound: bool = False,
    ) -> ScheduleOccurrence | None:
        with self._serialized():
            occurrence = self._occurrences.get(occurrence_id)
            if occurrence is None:
                return None
            claim_id = str(claim_id or "").strip()
            fence_token = str(fence_token or "").strip()
            dispatcher_epoch = max(0, int(dispatcher_epoch))
            if not claim_id:
                raise ValueError("claim_id 不能为空")
            if bool(fence_token) != bool(dispatcher_epoch):
                raise ValueError(
                    "fence_token 与 dispatcher_epoch 必须同时提供")
            status = ScheduleOccurrenceStatus(occurrence.status)
            if status is ScheduleOccurrenceStatus.PENDING:
                claimed = _replace_occurrence(
                    occurrence,
                    status=ScheduleOccurrenceStatus.CLAIMED,
                    claim_id=claim_id,
                    dispatcher_epoch=dispatcher_epoch,
                    fence_token=fence_token,
                    claimed_at=time.time() if now is None else now,
                )
                self._occurrences[occurrence_id] = claimed
                self._save()
                return claimed
            if (
                status is ScheduleOccurrenceStatus.CLAIMED
                and occurrence.claim_id == claim_id
                and occurrence.fence_token == fence_token
            ):
                return occurrence
            if (
                status is ScheduleOccurrenceStatus.CLAIMED
                and occurrence.fence_token
                and occurrence.fence_token == fence_token
            ):
                return occurrence
            if (
                status is ScheduleOccurrenceStatus.CLAIMED
                and reclaim_unbound
                and not occurrence.task_id
                and dispatcher_epoch > occurrence.dispatcher_epoch
            ):
                reclaimed = _replace_occurrence(
                    occurrence,
                    claim_id=claim_id,
                    dispatcher_epoch=dispatcher_epoch,
                    fence_token=fence_token,
                    claimed_at=time.time() if now is None else now,
                )
                self._occurrences[occurrence_id] = reclaimed
                self._save()
                return reclaimed
            if status is ScheduleOccurrenceStatus.CLAIMED:
                self._claim_conflicts[schedule_id] = (
                    self._claim_conflicts.get(schedule_id, 0) + 1)
                self._save()
            return None

    def adopt_claim(
        self,
        occurrence_id: str,
        *,
        dispatcher_epoch: int,
        fence_token: str,
        expected_task_id: str = "",
    ) -> ScheduleOccurrence | None:
        """Move an active claim/dispatch to a newer scheduler epoch.

        The occurrence itself is the compare-and-swap record. A stale owner
        cannot adopt because its execution epoch is not newer, while a new
        owner must still present the matching Task when one is already bound.
        """

        with self._serialized():
            occurrence = self._occurrences.get(occurrence_id)
            if occurrence is None:
                return None
            status = ScheduleOccurrenceStatus(occurrence.status)
            if status not in {
                ScheduleOccurrenceStatus.CLAIMED,
                ScheduleOccurrenceStatus.DISPATCHED,
            }:
                return None
            fence_token = str(fence_token or "").strip()
            dispatcher_epoch = max(0, int(dispatcher_epoch))
            if not fence_token or dispatcher_epoch <= 0:
                raise ValueError(
                    "adopt_claim 需要 fence_token 和 dispatcher_epoch")
            expected_task_id = str(expected_task_id or "").strip()
            if (
                expected_task_id
                and occurrence.task_id != expected_task_id
            ):
                raise ScheduleFenceConflict(
                    "occurrence 绑定的 Task 与接管请求不一致")
            if occurrence.fence_token == fence_token:
                return occurrence
            if dispatcher_epoch <= occurrence.dispatcher_epoch:
                raise ScheduleFenceConflict(
                    "调度器 epoch 未前进，不能接管 occurrence")
            adopted = _replace_occurrence(
                occurrence,
                dispatcher_epoch=dispatcher_epoch,
                fence_token=fence_token,
            )
            self._occurrences[occurrence_id] = adopted
            self._save()
            return adopted

    def mark_dispatched(
        self,
        occurrence_id: str,
        *,
        task_id: str,
        dispatched_at: float | None = None,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.DISPATCHED,
            dispatched_at=(
                time.time() if dispatched_at is None else dispatched_at),
            task_id=task_id,
            expected_fence_token=expected_fence_token,
            dispatcher_epoch=dispatcher_epoch,
        )

    def mark_completed(
        self,
        occurrence_id: str,
        *,
        completed_at: float | None = None,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.COMPLETED,
            completed_at=(
                time.time() if completed_at is None else completed_at),
            expected_fence_token=expected_fence_token,
            dispatcher_epoch=dispatcher_epoch,
        )

    def mark_skipped(
        self,
        occurrence_id: str,
        *,
        reason: str,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.SKIPPED,
            reason=reason,
            expected_fence_token=expected_fence_token,
            dispatcher_epoch=dispatcher_epoch,
        )

    def mark_failed(
        self,
        occurrence_id: str,
        *,
        reason: str,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.FAILED,
            reason=reason,
            expected_fence_token=expected_fence_token,
            dispatcher_epoch=dispatcher_epoch,
        )

    def mark_replaced(
        self,
        occurrence_id: str,
        *,
        replaced_by_id: str,
        reason: str = "coalesced into newer occurrence",
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.REPLACED,
            replaced_by_id=replaced_by_id,
            reason=reason,
            expected_fence_token=expected_fence_token,
            dispatcher_epoch=dispatcher_epoch,
        )

    def mark_prompt_required(
        self,
        occurrence_id: str,
        *,
        reason: str,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> ScheduleOccurrence:
        return self._transition(
            occurrence_id,
            ScheduleOccurrenceStatus.PROMPT_REQUIRED,
            reason=reason,
            expected_fence_token=expected_fence_token,
            dispatcher_epoch=dispatcher_epoch,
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

    def set_cursor(
        self,
        schedule_id: str,
        cursor: float,
        *,
        expected_fence_token: str = "",
        dispatcher_epoch: int = 0,
    ) -> None:
        with self._serialized():
            expected_fence_token = str(
                expected_fence_token or "").strip()
            dispatcher_epoch = max(0, int(dispatcher_epoch))
            current = self._cursor_fences.get(schedule_id)
            if expected_fence_token:
                current_epoch, current_fence = (
                    current if current is not None else (0, ""))
                if current_fence == expected_fence_token:
                    pass
                elif (
                    not current_fence
                    or dispatcher_epoch > current_epoch
                ):
                    self._cursor_fences[schedule_id] = (
                        dispatcher_epoch, expected_fence_token)
                else:
                    raise ScheduleFenceConflict(
                        "过期调度器不能推进 schedule cursor")
            elif current is not None:
                raise ScheduleFenceConflict(
                    "无 fence 调度器不能覆盖已加锁的 schedule cursor")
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
            expected_fence_token = str(
                changes.pop("expected_fence_token", "") or "").strip()
            dispatcher_epoch = max(
                0, int(str(changes.pop("dispatcher_epoch", 0) or 0)))
            current = _guard_fence(
                current,
                expected_fence_token=expected_fence_token,
                dispatcher_epoch=dispatcher_epoch,
            )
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
        cursor_fences = raw.get("cursor_fences")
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
        self._cursor_fences = {}
        if isinstance(cursor_fences, Mapping):
            for key, value in cursor_fences.items():
                if not isinstance(value, Mapping):
                    continue
                fence = str(value.get("fence_token") or "").strip()
                if fence:
                    self._cursor_fences[str(key)] = (
                        max(0, int(str(value.get("dispatcher_epoch") or 0))),
                        fence,
                    )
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
                    "cursor_fences": {
                        schedule_id: {
                            "dispatcher_epoch": epoch,
                            "fence_token": fence,
                        }
                        for schedule_id, (epoch, fence)
                        in sorted(self._cursor_fences.items())
                    },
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


class LocalScheduleLeaseStore:
    """Host-local scheduler lease with monotonic epochs and fence tokens.

    This coordinates processes that share this file on one host. It is not a
    distributed scheduler lock; multi-host deployments must implement the
    same ``ScheduleLeasePort`` with a database CAS or shared lease service.
    """

    VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._leases: dict[str, ScheduleLease] = {}
        self._epochs: dict[str, int] = {}
        self._load()

    def acquire_lease(
        self,
        *,
        scope_id: str,
        owner_id: str,
        lease_id: str,
        ttl_seconds: float,
        expected_execution_epoch: int = 0,
        now: float | None = None,
    ) -> ScheduleLease:
        with self._serialized():
            scope_id = str(scope_id or "").strip()
            owner_id = str(owner_id or "").strip()
            lease_id = str(lease_id or "").strip()
            if not scope_id or not owner_id or not lease_id:
                raise ValueError(
                    "Schedule lease 需要 scope/owner/lease ID")
            ttl = float(ttl_seconds)
            if ttl <= 0:
                raise ValueError("Schedule lease ttl_seconds 必须大于 0")
            current_time = time.time() if now is None else float(now)
            existing = self._leases.get(scope_id)
            if (
                expected_execution_epoch > 0
                and (
                    existing is None
                    or existing.execution_epoch
                    != expected_execution_epoch
                )
            ):
                raise ScheduleLeaseConflict(
                    "schedule lease epoch 与 expected_execution_epoch 不一致")
            if (
                existing is not None
                and existing.expires_at > current_time
            ):
                if (
                    existing.owner_id == owner_id
                    and existing.lease_id == lease_id
                ):
                    return existing
                raise ScheduleLeaseConflict(
                    f"schedule scope {scope_id} 仍由 "
                    f"{existing.owner_id} 持有")
            epoch = max(
                self._epochs.get(scope_id, 0),
                existing.execution_epoch if existing is not None else 0,
            ) + 1
            lease = ScheduleLease(
                scope_id=scope_id,
                lease_id=lease_id,
                owner_id=owner_id,
                execution_epoch=epoch,
                fence_token=f"schedule-fence-{uuid4().hex}",
                acquired_at=current_time,
                heartbeat_at=current_time,
                expires_at=current_time + ttl,
            )
            self._leases[scope_id] = lease
            self._epochs[scope_id] = epoch
            self._save()
            return lease

    def heartbeat_lease(
        self,
        *,
        scope_id: str,
        fence_token: str,
        ttl_seconds: float,
        now: float | None = None,
    ) -> ScheduleLease:
        with self._serialized():
            current_time = time.time() if now is None else float(now)
            ttl = float(ttl_seconds)
            if ttl <= 0:
                raise ValueError("Schedule lease ttl_seconds 必须大于 0")
            current = self._leases.get(str(scope_id or "").strip())
            if current is None:
                raise ScheduleLeaseConflict("schedule lease 不存在")
            if current.fence_token != str(fence_token or "").strip():
                raise ScheduleFenceConflict(
                    "schedule lease fence_token 不匹配")
            if current.expires_at <= current_time:
                raise ScheduleLeaseConflict(
                    "schedule lease 已过期，需重新获取 epoch")
            renewed = ScheduleLease(
                scope_id=current.scope_id,
                lease_id=current.lease_id,
                owner_id=current.owner_id,
                execution_epoch=current.execution_epoch,
                fence_token=current.fence_token,
                acquired_at=current.acquired_at,
                heartbeat_at=current_time,
                expires_at=current_time + ttl,
            )
            self._leases[renewed.scope_id] = renewed
            self._save()
            return renewed

    def release_lease(
        self,
        *,
        scope_id: str,
        fence_token: str,
        now: float | None = None,
    ) -> bool:
        del now
        with self._serialized():
            normalized_scope = str(scope_id or "").strip()
            current = self._leases.get(normalized_scope)
            if current is None:
                return False
            if current.fence_token != str(fence_token or "").strip():
                raise ScheduleFenceConflict(
                    "不能用过期 fence 释放 schedule lease")
            self._epochs[normalized_scope] = current.execution_epoch
            del self._leases[normalized_scope]
            self._save()
            return True

    def get_lease(self, scope_id: str) -> ScheduleLease | None:
        with self._serialized():
            return self._leases.get(str(scope_id or "").strip())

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
            self._leases = {}
            self._epochs = {}
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise ScheduleStoreCorrupt(
                f"读取 Schedule Lease Store 失败: {exc}") from exc
        if not isinstance(raw, Mapping) or raw.get("version") != self.VERSION:
            raise ScheduleStoreCorrupt("Schedule Lease Store 版本不兼容")
        leases = raw.get("leases")
        epochs = raw.get("epochs")
        self._leases = {}
        if isinstance(leases, list):
            for item in leases:
                if not isinstance(item, Mapping):
                    continue
                lease = ScheduleLease.from_mapping(item)
                self._leases[lease.scope_id] = lease
        self._epochs = {
            str(key): max(0, int(str(value)))
            for key, value in (
                epochs.items() if isinstance(epochs, Mapping) else ()
            )
        }
        self._epochs.update({
            scope_id: max(lease.execution_epoch, self._epochs.get(scope_id, 0))
            for scope_id, lease in self._leases.items()
        })

    def _save(self) -> None:
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": self.VERSION,
                    "leases": [
                        lease.to_dict()
                        for lease in sorted(
                            self._leases.values(),
                            key=lambda item: item.scope_id,
                        )
                    ],
                    "epochs": dict(sorted(self._epochs.items())),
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


def _guard_fence(
    occurrence: ScheduleOccurrence,
    *,
    expected_fence_token: str,
    dispatcher_epoch: int,
) -> ScheduleOccurrence:
    if not expected_fence_token:
        if occurrence.fence_token:
            raise ScheduleFenceConflict(
                "已加锁 occurrence 必须携带当前 fence_token")
        return occurrence
    if occurrence.fence_token == expected_fence_token:
        return occurrence
    if (
        not occurrence.fence_token
        or dispatcher_epoch > occurrence.dispatcher_epoch
    ):
        if dispatcher_epoch <= 0:
            raise ScheduleFenceConflict(
                "写 occurrence 需要正的 dispatcher_epoch")
        return _replace_occurrence(
            occurrence,
            dispatcher_epoch=dispatcher_epoch,
            fence_token=expected_fence_token,
        )
    raise ScheduleFenceConflict(
        "过期调度器不能写 occurrence")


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
    "LocalScheduleLeaseStore",
    "LocalScheduleStore",
    "ScheduleStoreCorrupt",
    "ScheduleStoreError",
]
