"""Durable task-scoped event journal with stable reconnect cursors."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping, Optional, Sequence

from krelcode.contracts.task_lifecycle import EventLogIntegrityResult, TaskEventCompactionResult, TaskEventJournalPort, TaskEventRetentionPolicy, TaskEventSnapshot
from krelcode.contracts.task_lifecycle import TaskEventCursor
from krelcode.core.redact import SecretRedactor
from krelcode.core.durable_files import atomic_write_text, fsync_directory


class TaskEventJournalError(RuntimeError):
    pass


class TaskEventJournalCorruption(TaskEventJournalError):
    pass


class LocalTaskEventJournal(TaskEventJournalPort):
    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.path = Path(path) if path is not None else None
        self.redactor = redactor
        self._lock = threading.RLock()
        self._memory: list[dict[str, object]] = []
        self._latest: dict[str, TaskEventCursor] = {}
        self._event_ids: dict[tuple[str, str], TaskEventCursor] = {}
        self._snapshots: dict[str, TaskEventSnapshot] = {}
        self._write_latencies_ms: list[float] = []
        self.snapshot_dir = (
            Path(str(self.path) + ".snapshots")
            if self.path is not None else None
        )
        self._observed_size = -1
        self._observed_mtime_ns = -1
        self._physical_error = ""
        self._records_by_task: dict[str, list[dict[str, object]]] = {}
        # 已解析的记录：read() 之前每次都要 _read_file()（整文件 JSON 解析），
        # 而一次 turn 里 read 会被调用多次、文件还在增长 → O(n²)。
        self._records: list[dict[str, object]] = []
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._reload()

    def append(
        self,
        task_id: str,
        payload: Mapping[str, object],
        *,
        event_type: str = "",
        parent_task_id: str = "",
        event_id: str = "",
    ) -> TaskEventCursor:
        identifier = str(task_id or "").strip()
        if not identifier:
            raise ValueError("task event 必须提供 task_id")
        with self._lock, self._file_lock():
            self._reload_if_changed()
            current = self._latest.get(identifier, TaskEventCursor())
            sequence = current.sequence + 1
            resolved_event_id = str(event_id or uuid.uuid4().hex)
            existing = self._event_ids.get((identifier, resolved_event_id))
            if existing is not None:
                return existing
            snapshot = self._snapshots.get(identifier)
            if (
                snapshot is not None
                and resolved_event_id in snapshot.event_ids
            ):
                raise TaskEventJournalError(
                    f"event id 已存在于压缩快照: {resolved_event_id}")
            timestamp = time.time()
            normalized = _normalize(dict(payload))
            resolved = dict(normalized) if isinstance(normalized, dict) else {}
            if self.redactor is not None:
                rendered = self.redactor.redact(json.dumps(
                    resolved, ensure_ascii=False, sort_keys=True, default=str))
                try:
                    decoded = json.loads(rendered)
                except json.JSONDecodeError:
                    decoded = {"redacted": rendered}
                resolved = decoded if isinstance(decoded, dict) else {}
            digest = _digest(
                identifier,
                parent_task_id,
                sequence,
                resolved_event_id,
                event_type,
                timestamp,
                resolved,
                current.digest,
            )
            record = {
                "task_id": identifier,
                "parent_task_id": str(parent_task_id or ""),
                "sequence": sequence,
                "event_id": resolved_event_id,
                "event_type": str(event_type or resolved.get("type") or "event"),
                "timestamp": timestamp,
                "previous_hash": current.digest,
                "digest": digest,
                "payload": resolved,
            }
            started = time.perf_counter()
            try:
                created = self._write(record)
            finally:
                self._write_latencies_ms.append(
                    (time.perf_counter() - started) * 1000.0)
                if len(self._write_latencies_ms) > 2_000:
                    del self._write_latencies_ms[:-2_000]
            cursor = TaskEventCursor(
                sequence=sequence,
                event_id=resolved_event_id,
                digest=digest,
                updated_at=timestamp,
            )
            self._latest[identifier] = cursor
            self._event_ids[(identifier, resolved_event_id)] = cursor
            if self.path is not None:
                self._records.append(record)
                self._records_by_task.setdefault(
                    identifier, []).append(record)
                if created:
                    self._physical_error = ""
            return cursor

    def read(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1_000,
    ) -> Sequence[Mapping[str, object]]:
        identifier = str(task_id or "").strip()
        if not identifier or limit < 1:
            return ()
        with self._lock, self._file_lock():
            self._reload_if_changed()
            records = (
                self._records if self.path is not None else self._memory)
            output: list[dict[str, object]] = []
            snapshot = self._snapshots.get(identifier)
            base_sequence = (
                snapshot.through_sequence if snapshot is not None else 0)
            if (
                snapshot is not None
                and max(0, int(after_sequence)) < snapshot.through_sequence
            ):
                output.append({
                    "task_id": identifier,
                    "sequence": snapshot.through_sequence,
                    "event_id": snapshot.through_event_id,
                    "event_type": "event_snapshot",
                    "timestamp": snapshot.created_at,
                    "previous_hash": "",
                    "digest": snapshot.through_digest,
                    "payload": snapshot.to_dict(),
                })
            output.extend(
                dict(record)
                for record in records
                if str(record.get("task_id") or "") == identifier
                and _int_value(record.get("sequence")) > max(
                    0, int(after_sequence), base_sequence)
            )
            return tuple(output[:int(limit)])

    def verify(
        self,
        task_id: str,
        *,
        expected_cursor: TaskEventCursor | None = None,
    ) -> EventLogIntegrityResult:
        identifier = str(task_id or "").strip()
        with self._lock, self._file_lock():
            self._reload_if_changed()
            if self.path is not None:
                records = self._records_by_task.get(identifier, ())
                physical_error = self._physical_error
            else:
                records = [
                    item for item in self._memory
                    if str(item.get("task_id") or "") == identifier]
                physical_error = ""
            if physical_error:
                return EventLogIntegrityResult(
                    task_id=identifier,
                    valid=False,
                    error_code="event_log_truncated_or_malformed",
                    reason=physical_error,
                )
            snapshot = self._snapshots.get(identifier)
            current = (
                TaskEventCursor(
                    sequence=snapshot.through_sequence,
                    event_id=snapshot.through_event_id,
                    digest=snapshot.through_digest,
                    updated_at=snapshot.created_at,
                )
                if snapshot is not None else TaskEventCursor()
            )
            expected_sequence = current.sequence + 1
            seen_ids: set[str] = set(
                snapshot.event_ids if snapshot is not None else ())
            cursors: dict[int, TaskEventCursor] = {}
            checked = 0
            for record in records:
                if str(record.get("task_id") or "") != identifier:
                    continue
                sequence = _int_value(record.get("sequence"))
                if sequence <= current.sequence:
                    continue
                checked += 1
                event_id = str(record.get("event_id") or "")
                event_type = str(record.get("event_type") or "")
                timestamp = _float_value(record.get("timestamp"))
                previous_hash = str(record.get("previous_hash") or "")
                digest = str(record.get("digest") or "")
                payload = record.get("payload")
                if sequence != expected_sequence:
                    return EventLogIntegrityResult(
                        task_id=identifier,
                        valid=False,
                        checked_events=checked,
                        latest_cursor=current,
                        last_trusted_cursor=current,
                        error_code="event_sequence_gap",
                        reason=(
                            f"expected sequence {expected_sequence}, "
                            f"got {sequence}"),
                        failed_sequence=sequence,
                    )
                if not event_id or event_id in seen_ids:
                    return EventLogIntegrityResult(
                        task_id=identifier,
                        valid=False,
                        checked_events=checked,
                        latest_cursor=current,
                        last_trusted_cursor=current,
                        error_code="duplicate_event_id",
                        reason=f"duplicate event id: {event_id}",
                        failed_sequence=sequence,
                    )
                if previous_hash != current.digest:
                    return EventLogIntegrityResult(
                        task_id=identifier,
                        valid=False,
                        checked_events=checked,
                        latest_cursor=current,
                        last_trusted_cursor=current,
                        error_code="event_previous_hash_mismatch",
                        reason=(
                            f"previous_hash mismatch at sequence {sequence}"),
                        failed_sequence=sequence,
                    )
                resolved_payload = (
                    dict(payload) if isinstance(payload, Mapping) else {})
                computed = _digest(
                    identifier,
                    str(record.get("parent_task_id") or ""),
                    sequence,
                    event_id,
                    event_type,
                    timestamp,
                    resolved_payload,
                    previous_hash,
                )
                if not digest or digest != computed:
                    return EventLogIntegrityResult(
                        task_id=identifier,
                        valid=False,
                        checked_events=checked,
                        latest_cursor=current,
                        last_trusted_cursor=current,
                        error_code="event_digest_mismatch",
                        reason=f"digest mismatch at sequence {sequence}",
                        failed_sequence=sequence,
                    )
                seen_ids.add(event_id)
                current = TaskEventCursor(
                    sequence=sequence,
                    event_id=event_id,
                    digest=digest,
                    updated_at=timestamp,
                )
                cursors[sequence] = current
                expected_sequence += 1
            if expected_cursor is not None:
                expected = expected_cursor
                if expected.sequence <= 0:
                    pass
                elif expected.sequence < (
                    snapshot.through_sequence if snapshot else 0
                ):
                    return EventLogIntegrityResult(
                        task_id=identifier,
                        valid=False,
                        checked_events=checked,
                        latest_cursor=current,
                        last_trusted_cursor=current,
                        error_code="state_cursor_predates_snapshot",
                        reason=(
                            "task state cursor predates compacted snapshot"),
                        failed_sequence=expected.sequence,
                    )
                elif (
                    snapshot is not None
                    and expected.sequence == snapshot.through_sequence
                    and (
                        expected.event_id != snapshot.through_event_id
                        or expected.digest != snapshot.through_digest
                    )
                ):
                    return EventLogIntegrityResult(
                        task_id=identifier,
                        valid=False,
                        checked_events=checked,
                        latest_cursor=current,
                        last_trusted_cursor=current,
                        error_code="state_cursor_mismatch",
                        reason=(
                            "task state cursor does not match "
                            "compacted snapshot"),
                        failed_sequence=expected.sequence,
                    )
                elif (
                    not (
                        snapshot is not None
                        and expected.sequence == snapshot.through_sequence
                    )
                    and
                    expected.sequence not in cursors
                    or expected.event_id != cursors[
                        expected.sequence].event_id
                    or expected.digest != cursors[
                        expected.sequence].digest
                ):
                    return EventLogIntegrityResult(
                        task_id=identifier,
                        valid=False,
                        checked_events=checked,
                        latest_cursor=current,
                        last_trusted_cursor=current,
                        error_code="state_cursor_mismatch",
                        reason=(
                            "task state cursor does not match journal head"),
                        failed_sequence=expected.sequence,
                    )
            return EventLogIntegrityResult(
                task_id=identifier,
                valid=True,
                checked_events=checked,
                latest_cursor=current,
                last_trusted_cursor=current,
            )

    def compact(
        self,
        task_id: str,
        policy: TaskEventRetentionPolicy | None = None,
    ) -> TaskEventCompactionResult:
        identifier = str(task_id or "").strip()
        if not identifier:
            raise ValueError("task_id 不能为空")
        retention = policy or TaskEventRetentionPolicy()
        with self._lock, self._file_lock():
            self._reload()
            if self.path is not None:
                records, error = self._read_file_strict()
                if error:
                    raise TaskEventJournalCorruption(error)
            else:
                records = [dict(item) for item in self._memory]
            task_records = [
                item for item in records
                if str(item.get("task_id") or "") == identifier
            ]
            task_records.sort(key=lambda item: _int_value(
                item.get("sequence")))
            removable_limit = max(0, len(task_records) - retention.retain_last)
            remove_count = 0
            protected = 0
            for record in task_records[:removable_limit]:
                event_type = str(record.get("event_type") or "")
                if retention.preserves(event_type):
                    protected += 1
                    break
                remove_count += 1
            if remove_count <= 0:
                snapshot = self._snapshots.get(identifier) or TaskEventSnapshot(
                    snapshot_id=f"snapshot-{identifier}-0-{uuid.uuid4().hex[:8]}",
                    task_id=identifier,
                    through_sequence=0,
                    through_digest="",
                    created_at=time.time(),
                )
                self._write_snapshot(snapshot)
                return TaskEventCompactionResult(
                    task_id=identifier,
                    snapshot=snapshot,
                    retained_events=len(task_records),
                    protected_events=protected,
                )
            removed = task_records[:remove_count]
            through = removed[-1]
            previous = self._snapshots.get(identifier)
            snapshot = TaskEventSnapshot(
                snapshot_id=(
                    f"snapshot-{identifier}-"
                    f"{_int_value(through.get('sequence'))}-"
                    f"{uuid.uuid4().hex[:8]}"
                ),
                task_id=identifier,
                through_sequence=_int_value(through.get("sequence")),
                through_event_id=str(through.get("event_id") or ""),
                through_digest=str(through.get("digest") or ""),
                event_ids=(
                    (previous.event_ids if previous is not None else ())
                    + tuple(
                        str(item.get("event_id") or "")
                        for item in removed
                        if item.get("event_id")
                    )
                ),
                created_at=time.time(),
                metadata={
                    "retain_last": retention.retain_last,
                    "compacted_event_ids": [
                        str(item.get("event_id") or "") for item in removed
                    ],
                },
            )
            self._write_snapshot(snapshot)
            removed_ids = {
                str(item.get("event_id") or "") for item in removed
            }
            kept = [
                item for item in records
                if not (
                    str(item.get("task_id") or "") == identifier
                    and str(item.get("event_id") or "") in removed_ids
                )
            ]
            if self.path is not None:
                atomic_write_text(
                    self.path,
                    "".join(json.dumps(
                        item,
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ) + "\n" for item in kept),
                )
            else:
                self._memory = kept
            self._reload()
            return TaskEventCompactionResult(
                task_id=identifier,
                snapshot=snapshot,
                removed_events=remove_count,
                retained_events=len(task_records) - remove_count,
                protected_events=protected,
            )

    def cursor(self, task_id: str) -> TaskEventCursor:
        with self._lock:
            self._reload_if_changed()
            return self._latest.get(str(task_id or ""), TaskEventCursor())

    def cursor_for_event(
        self,
        task_id: str,
        event_id: str,
    ) -> TaskEventCursor | None:
        with self._lock:
            self._reload_if_changed()
            return self._event_ids.get((
                str(task_id or ""),
                str(event_id or ""),
            ))

    def stats(self) -> dict[str, float]:
        with self._lock:
            values = sorted(self._write_latencies_ms[-1_000:])
            p95 = (
                values[min(len(values) - 1, int((len(values) - 1) * .95))]
                if values else 0.0
            )
            return {
                "append_p95_ms": p95,
                "append_samples": float(len(values)),
            }

    def _write(self, record: Mapping[str, object]) -> bool:
        if self.path is None:
            self._memory.append(dict(record))
            return False
        # 目录项只在文件创建时变化；对已存在文件的 append 只需 fsync 文件本身。
        # 之前每条事件都 fsync 目录：一次 turn ~65 次多余的目录同步。
        created = not self.path.exists()
        try:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(
                    record,
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            if created:
                fsync_directory(self.path.parent)
            stat = self.path.stat()
            self._observed_size = stat.st_size
            self._observed_mtime_ns = stat.st_mtime_ns
            return created
        except OSError as exc:
            raise RuntimeError(f"task event journal 写入失败: {exc}") from exc

    def _reload_if_changed(self) -> None:
        if self.path is None:
            return
        try:
            stat = self.path.stat()
            size, mtime_ns = stat.st_size, stat.st_mtime_ns
        except OSError:
            size, mtime_ns = 0, -1
        if size != self._observed_size or mtime_ns != self._observed_mtime_ns:
            self._reload()

    def _reload(self) -> None:
        self._load_snapshots()
        if self.path is not None:
            records, physical_error = self._read_file_strict()
            if physical_error:
                records = self._read_file()
        else:
            records = self._memory
            physical_error = ""
        self._physical_error = physical_error
        by_task: dict[str, list[dict[str, object]]] = {}
        latest: dict[str, TaskEventCursor] = {}
        event_ids: dict[tuple[str, str], TaskEventCursor] = {}
        for task_id, snapshot in self._snapshots.items():
            latest[task_id] = TaskEventCursor(
                sequence=snapshot.through_sequence,
                event_id=snapshot.through_event_id,
                digest=snapshot.through_digest,
                updated_at=snapshot.created_at,
            )
        for record in records:
            task_id = str(record.get("task_id") or "")
            if not task_id:
                continue
            latest[task_id] = TaskEventCursor(
                sequence=_int_value(record.get("sequence")),
                event_id=str(record.get("event_id") or ""),
                digest=str(record.get("digest") or ""),
                updated_at=_float_value(record.get("timestamp")),
            )
            by_task.setdefault(task_id, []).append(record)
            event_id = str(record.get("event_id") or "")
            if event_id:
                event_ids[(task_id, event_id)] = latest[task_id]
        self._records = list(records)
        self._records_by_task = by_task
        self._latest = latest
        self._event_ids = event_ids
        try:
            stat = self.path.stat() if self.path is not None else None
            self._observed_size = stat.st_size if stat else 0
            self._observed_mtime_ns = stat.st_mtime_ns if stat else -1
        except OSError:
            self._observed_size = 0
            self._observed_mtime_ns = -1

    def _read_file(self) -> list[dict[str, object]]:
        assert self.path is not None
        try:
            lines = self.path.read_text(
                encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        records: list[dict[str, object]] = []
        for line in lines:
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, Mapping):
                records.append(dict(value))
        return records

    def _read_file_strict(
        self,
    ) -> tuple[list[dict[str, object]], str]:
        assert self.path is not None
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            return [], f"event journal read failed: {exc}"
        if raw and not raw.endswith(b"\n"):
            return [], "event journal has a truncated final record"
        records: list[dict[str, object]] = []
        for index, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                return [], f"event journal line {index} is invalid JSON"
            if not isinstance(value, Mapping):
                return [], f"event journal line {index} is not an object"
            records.append(dict(value))
        return records, ""

    def _load_snapshots(self) -> None:
        snapshots: dict[str, TaskEventSnapshot] = {}
        if self.snapshot_dir is not None and self.snapshot_dir.is_dir():
            for path in self.snapshot_dir.glob("*.json"):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(raw, Mapping):
                    continue
                event_ids = raw.get("event_ids")
                metadata = raw.get("metadata")
                try:
                    snapshot = TaskEventSnapshot(
                        snapshot_id=str(raw.get("snapshot_id") or ""),
                        task_id=str(raw.get("task_id") or ""),
                        through_sequence=int(str(
                            raw.get("through_sequence") or 0)),
                        through_event_id=str(
                            raw.get("through_event_id") or ""),
                        through_digest=str(
                            raw.get("through_digest") or ""),
                        event_ids=tuple(
                            str(item) for item in (
                                event_ids
                                if isinstance(event_ids, list)
                                else ()
                            )
                        ),
                        created_at=float(str(
                            raw.get("created_at") or 0.0)),
                        metadata=(
                            dict(metadata)
                            if isinstance(metadata, Mapping)
                            else {}
                        ),
                    )
                except (TypeError, ValueError):
                    continue
                previous = snapshots.get(snapshot.task_id)
                if (
                    previous is None
                    or snapshot.through_sequence >= previous.through_sequence
                ):
                    snapshots[snapshot.task_id] = snapshot
        self._snapshots = snapshots

    def _write_snapshot(self, snapshot: TaskEventSnapshot) -> None:
        if self.snapshot_dir is None:
            self._snapshots[snapshot.task_id] = snapshot
            return
        safe_task_id = "".join(
            char if char.isalnum() or char in {"-", "_"} else "_"
            for char in snapshot.task_id
        )
        target = self.snapshot_dir / (
            f"{safe_task_id}-{snapshot.through_sequence:012d}-"
            f"{snapshot.snapshot_id.rsplit('-', 1)[-1]}.json"
        )
        atomic_write_text(
            target,
            json.dumps(
                snapshot.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n",
        )
        self._snapshots[snapshot.task_id] = snapshot

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        if self.path is None:
            yield
            return
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        try:
            try:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            yield
        finally:
            try:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            os.close(descriptor)


def _digest(
    task_id: str,
    parent_task_id: str,
    sequence: int,
    event_id: str,
    event_type: str,
    timestamp: float,
    payload: Mapping[str, object],
    previous_hash: str,
) -> str:
    value = {
        "task_id": task_id,
        "parent_task_id": parent_task_id,
        "sequence": sequence,
        "event_id": event_id,
        "event_type": event_type,
        "timestamp": timestamp,
        "payload": payload,
        "previous_hash": previous_hash,
    }
    return hashlib.sha256(json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


def _normalize(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_normalize(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _int_value(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _float_value(value: object) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return 0.0


__all__ = [
    "LocalTaskEventJournal",
    "TaskEventJournalCorruption",
    "TaskEventJournalError",
]
