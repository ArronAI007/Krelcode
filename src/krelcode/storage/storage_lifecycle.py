"""SQLite lifecycle registry and policy-driven storage reaper."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Callable, Iterator, Mapping

from ..contracts.storage_lifecycle import (
    StorageCostModel,
    StorageLifecycleAction,
    StorageLifecycleEvent,
    StorageLifecycleEventType,
    StorageLifecyclePolicy,
    StorageLifecycleReapResult,
    StorageLifecycleRecord,
    StorageLifecycleStatus,
    StorageObjectKind,
    StorageRetentionClass,
    StorageScope,
    StorageTemperature,
)


class StorageLifecycleRegistryError(RuntimeError):
    pass


class LocalStorageLifecycleRegistry:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def put(
        self,
        record: StorageLifecycleRecord,
    ) -> StorageLifecycleRecord:
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                INSERT INTO lifecycle_records (
                    object_id, object_kind, tenant_id, principal_id,
                    project_id, session_id, task_id, temperature, status,
                    retention_class, terminal, legal_hold, expires_at,
                    created_at, updated_at, last_accessed_at, reference_count,
                    size_bytes, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          ?, ?)
                ON CONFLICT(object_id) DO UPDATE SET
                    object_kind=excluded.object_kind,
                    tenant_id=excluded.tenant_id,
                    principal_id=excluded.principal_id,
                    project_id=excluded.project_id,
                    session_id=excluded.session_id,
                    task_id=excluded.task_id,
                    temperature=excluded.temperature,
                    status=excluded.status,
                    retention_class=excluded.retention_class,
                    terminal=excluded.terminal,
                    legal_hold=excluded.legal_hold,
                    expires_at=excluded.expires_at,
                    created_at=excluded.created_at,
                    updated_at=excluded.updated_at,
                    last_accessed_at=excluded.last_accessed_at,
                    reference_count=excluded.reference_count,
                    size_bytes=excluded.size_bytes,
                    payload_json=excluded.payload_json
                """,
                (
                    record.object_id,
                    StorageObjectKind(record.object_kind).value,
                    record.scope.tenant_id,
                    record.scope.principal_id,
                    record.scope.project_id,
                    record.scope.session_id,
                    record.scope.task_id,
                    StorageTemperature(record.temperature).value,
                    StorageLifecycleStatus(record.status).value,
                    StorageRetentionClass(record.retention_class).value,
                    int(record.terminal),
                    int(record.legal_hold),
                    record.expires_at,
                    record.created_at,
                    record.updated_at,
                    record.last_accessed_at,
                    record.reference_count,
                    record.size_bytes,
                    json.dumps(
                        record.to_dict(),
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ),
                ),
            )
        return record

    def get(self, object_id: str) -> StorageLifecycleRecord | None:
        with self._lock, self._connection() as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM lifecycle_records
                WHERE object_id = ?
                """,
                (str(object_id or ""),),
            ).fetchone()
        return _record_from_payload(row[0]) if row is not None else None

    def list_records(
        self,
        *,
        tenant_id: str = "",
        project_id: str = "",
        object_kind: StorageObjectKind | str | None = None,
        limit: int = 100_000,
    ) -> tuple[StorageLifecycleRecord, ...]:
        clauses: list[str] = []
        values: list[object] = []
        if tenant_id:
            clauses.append("tenant_id = ?")
            values.append(str(tenant_id))
        if project_id:
            clauses.append("project_id = ?")
            values.append(str(project_id))
        if object_kind is not None:
            clauses.append("object_kind = ?")
            values.append(StorageObjectKind(object_kind).value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(max(1, int(limit)))
        with self._lock, self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT payload_json FROM lifecycle_records
                {where}
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                tuple(values),
            ).fetchall()
        return tuple(
            record for row in rows
            if (record := _record_from_payload(row[0])) is not None
        )

    def delete(self, object_id: str) -> bool:
        with self._lock, self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM lifecycle_records WHERE object_id = ?",
                (str(object_id or ""),),
            )
            return cursor.rowcount > 0

    def stats(self) -> dict[str, object]:
        with self._lock, self._connection() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM lifecycle_records").fetchone()[0]
            by_kind = {
                str(row[0]): int(row[1])
                for row in connection.execute(
                    """
                    SELECT object_kind, COUNT(*)
                    FROM lifecycle_records GROUP BY object_kind
                    """
                ).fetchall()
            }
            by_temperature = {
                str(row[0]): int(row[1])
                for row in connection.execute(
                    """
                    SELECT temperature, COUNT(*)
                    FROM lifecycle_records GROUP BY temperature
                    """
                ).fetchall()
            }
        return {
            "total": int(total),
            "by_kind": by_kind,
            "by_temperature": by_temperature,
        }

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS lifecycle_records (
                    object_id TEXT PRIMARY KEY,
                    object_kind TEXT NOT NULL,
                    tenant_id TEXT NOT NULL DEFAULT '',
                    principal_id TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    temperature TEXT NOT NULL,
                    status TEXT NOT NULL,
                    retention_class TEXT NOT NULL,
                    terminal INTEGER NOT NULL DEFAULT 0,
                    legal_hold INTEGER NOT NULL DEFAULT 0,
                    expires_at REAL,
                    created_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0,
                    last_accessed_at REAL NOT NULL DEFAULT 0,
                    reference_count INTEGER NOT NULL DEFAULT 0,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lifecycle_tenant_status
                    ON lifecycle_records(tenant_id, status);
                CREATE INDEX IF NOT EXISTS idx_lifecycle_project_kind
                    ON lifecycle_records(project_id, object_kind);
                CREATE INDEX IF NOT EXISTS idx_lifecycle_expiry
                    ON lifecycle_records(expires_at);
            """)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(self.path, timeout=30.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            with connection:
                yield connection
        except sqlite3.Error as exc:
            raise StorageLifecycleRegistryError(
                f"Storage Lifecycle Registry 打开失败: {exc}") from exc
        finally:
            if connection is not None:
                connection.close()


LifecycleHandler = Callable[
    [StorageLifecycleRecord, StorageLifecycleAction], bool]


class LocalStorageLifecycleReaper:
    def __init__(
        self,
        registry: LocalStorageLifecycleRegistry,
        *,
        policy: StorageLifecyclePolicy | None = None,
        handlers: Mapping[
            StorageObjectKind | str, LifecycleHandler] | None = None,
        metrics_store: object | None = None,
        cost_model: StorageCostModel | None = None,
        interval_seconds: float = 3600.0,
        reference_count_provider: Callable[[str], int] | None = None,
        cost_ledger: object | None = None,
    ) -> None:
        self.registry = registry
        self.policy = policy or StorageLifecyclePolicy()
        self.handlers = {
            StorageObjectKind(key): value
            for key, value in (handlers or {}).items()
        }
        self.metrics_store = metrics_store
        self.cost_model = cost_model or StorageCostModel()
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.reference_count_provider = reference_count_provider
        self.cost_ledger = cost_ledger
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(
            self._run(), name="storage-lifecycle-reaper")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.reap)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(self.interval_seconds)

    def record_workspace_archived(self, workspace: object) -> None:
        workspace_id = str(
            getattr(workspace, "workspace_id", "") or "")
        if not workspace_id:
            return
        now = float(getattr(workspace, "updated_at", 0.0) or time.time())
        record = StorageLifecycleRecord(
            object_id=workspace_id,
            object_kind=StorageObjectKind.WORKSPACE,
            scope=StorageScope(
                tenant_id=str(getattr(workspace, "tenant_id", "") or ""),
                principal_id=str(
                    getattr(workspace, "owner_principal_id", "") or ""),
                project_id=str(getattr(workspace, "project_id", "") or ""),
                session_id=str(getattr(workspace, "session_id", "") or ""),
            ),
            physical_backend="workspace-store",
            location=workspace_id,
            created_at=float(
                getattr(workspace, "created_at", 0.0) or now),
            updated_at=now,
            retention_class=StorageRetentionClass.LONG_TERM,
            temperature=StorageTemperature.ARCHIVED,
            status=StorageLifecycleStatus.ARCHIVED,
            terminal=True,
        )
        self.registry.put(record)
        self._event(record, StorageLifecycleEventType.ARCHIVED)

    def reap(
        self,
        *,
        now: float | None = None,
        tenant_id: str = "",
        project_id: str = "",
        dry_run: bool = False,
    ) -> StorageLifecycleReapResult:
        records = self.registry.list_records(
            tenant_id=tenant_id,
            project_id=project_id,
        )
        archived: list[str] = []
        deleted: list[str] = []
        quarantined: list[str] = []
        kept: list[str] = []
        errors: list[str] = []
        for record in records:
            if callable(self.reference_count_provider):
                try:
                    reference_count = int(self.reference_count_provider(
                        record.object_id))
                    if reference_count > record.reference_count:
                        record = replace(
                            record,
                            reference_count=reference_count,
                        )
                        self.registry.put(record)
                except Exception:
                    pass
            action = self.policy.decide(record, now=now)
            temperature = self.policy.classify(record, now=now)
            if dry_run:
                if action is StorageLifecycleAction.DELETE:
                    deleted.append(record.object_id)
                elif action is StorageLifecycleAction.ARCHIVE_COLD:
                    archived.append(record.object_id)
                elif action is StorageLifecycleAction.QUARANTINE:
                    quarantined.append(record.object_id)
                else:
                    kept.append(record.object_id)
                continue
            handler = self.handlers.get(StorageObjectKind(record.object_kind))
            try:
                if action is StorageLifecycleAction.DELETE:
                    if handler is None or not handler(record, action):
                        raise RuntimeError("no delete handler or delete failed")
                    deleted.append(record.object_id)
                    self._mark(
                        record,
                        status=StorageLifecycleStatus.DELETED,
                        temperature=StorageTemperature.ARCHIVED,
                    )
                    self._event(
                        record,
                        StorageLifecycleEventType.DELETED,
                    )
                elif action is StorageLifecycleAction.ARCHIVE_COLD:
                    if handler is None or not handler(record, action):
                        raise RuntimeError(
                            "no archive handler or archive failed")
                    archived.append(record.object_id)
                    self._mark(
                        record,
                        status=StorageLifecycleStatus.ARCHIVED,
                        temperature=StorageTemperature.ARCHIVED,
                    )
                    self._event(
                        record,
                        StorageLifecycleEventType.ARCHIVED,
                    )
                elif action is StorageLifecycleAction.QUARANTINE:
                    if handler is not None:
                        handler(record, action)
                    quarantined.append(record.object_id)
                    self._mark(
                        record,
                        status=StorageLifecycleStatus.QUARANTINED,
                        temperature=StorageTemperature.COLD,
                    )
                    self._event(
                        record,
                        StorageLifecycleEventType.QUARANTINED,
                    )
                else:
                    kept.append(record.object_id)
                    if temperature is not StorageTemperature(
                        record.temperature
                    ):
                        self._mark(
                            record,
                            status=StorageLifecycleStatus(record.status),
                            temperature=temperature,
                        )
                        self._event(
                            record,
                            StorageLifecycleEventType.TEMPERATURE_CHANGED,
                            metadata={"temperature": temperature.value},
                        )
            except Exception as exc:
                errors.append(
                    f"{record.object_id}: {type(exc).__name__}: {exc}")
                self._event(
                    record,
                    StorageLifecycleEventType.MIGRATION_FAILED,
                    metadata={"error": str(exc), "action": action.value},
                )
        return StorageLifecycleReapResult(
            processed=len(records),
            archived=tuple(archived),
            deleted=tuple(deleted),
            quarantined=tuple(quarantined),
            kept=tuple(kept),
            errors=tuple(errors),
            dry_run=dry_run,
        )

    def _mark(
        self,
        record: StorageLifecycleRecord,
        *,
        status: StorageLifecycleStatus,
        temperature: StorageTemperature,
    ) -> StorageLifecycleRecord:
        updated = replace(
            record,
            status=status,
            temperature=temperature,
            updated_at=time.time(),
        )
        return self.registry.put(updated)

    def _event(
        self,
        record: StorageLifecycleRecord,
        event_type: StorageLifecycleEventType,
        *,
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        recorder = getattr(self.metrics_store, "record", None)
        estimate = self.cost_model.estimate(
            size_bytes=record.size_bytes,
            restore_required=event_type
            is StorageLifecycleEventType.RESTORED,
        )
        lifecycle_event = StorageLifecycleEvent(
            event_type=event_type,
            object_kind=record.object_kind,
            object_id=record.object_id,
            tenant_id=record.scope.tenant_id,
            size_bytes=record.size_bytes,
            cost=estimate.total,
            metadata={
                "project_id": record.scope.project_id,
                **dict(metadata or {}),
            },
        )
        if callable(recorder):
            try:
                recorder(lifecycle_event)
            except Exception:
                pass
        record_cost = getattr(self.cost_ledger, "record_storage_event", None)
        if callable(record_cost):
            try:
                record_cost(lifecycle_event)
            except Exception:
                pass


def _record_from_payload(payload: object) -> StorageLifecycleRecord | None:
    try:
        raw = json.loads(str(payload))
        return (
            StorageLifecycleRecord.from_mapping(raw)
            if isinstance(raw, Mapping) else None
        )
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


__all__ = [
    "LifecycleHandler",
    "LocalStorageLifecycleReaper",
    "LocalStorageLifecycleRegistry",
    "StorageLifecycleRegistryError",
]
