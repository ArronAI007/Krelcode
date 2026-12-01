"""Durable derived-view jobs, read metrics and stale-hit tracking."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping

from ..contracts.derived_view import (
    DerivedJobStatus,
    DerivedReadDecision,
    DerivedViewJob,
    DerivedViewKind,
    DerivedViewMetrics,
    DerivedViewWatermark,
    ReadConsistencyMode,
)
from .runtime_catalog import register_derived_view


class DerivedViewRuntimeError(RuntimeError):
    pass


class LocalDerivedViewRuntimeStore:
    """SQLite-backed outbox and read telemetry for derived views."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.RLock()
        self.state_object_catalog: object | None = None
        self._initialize()

    def enqueue(
        self,
        *,
        view_id: str,
        kind: DerivedViewKind | str,
        source_watermark: str,
        idempotency_key: str,
        payload: Mapping[str, object] | None = None,
        available_at: float = 0.0,
    ) -> DerivedViewJob:
        now = time.time()
        job_id = f"dvjob-{uuid.uuid4().hex[:16]}"
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO derived_jobs (
                    job_id, view_id, kind, source_watermark,
                    idempotency_key, status, attempts, available_at,
                    created_at, started_at, finished_at, lease_until,
                    last_error, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 0, 0, 0, '', ?)
                """,
                (
                    job_id,
                    str(view_id),
                    DerivedViewKind(kind).value,
                    str(source_watermark),
                    str(idempotency_key),
                    DerivedJobStatus.PENDING.value,
                    max(now, float(available_at or now)),
                    now,
                    json.dumps(
                        dict(payload or {}),
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ),
                ),
            )
            row = connection.execute(
                "SELECT * FROM derived_jobs WHERE idempotency_key = ?",
                (str(idempotency_key),),
            ).fetchone()
        if row is None:
            raise DerivedViewRuntimeError("Derived View job 入队失败")
        return _job_from_row(row)

    def claim(
        self,
        *,
        limit: int = 1,
        lease_ms: int = 60_000,
        now: float | None = None,
        job_id: str = "",
    ) -> tuple[DerivedViewJob, ...]:
        current = time.time() if now is None else float(now)
        with self._lock, self._connection() as connection:
            self._recover_expired(connection, current)
            job_clause = " AND job_id = ?" if job_id else ""
            claim_values: list[object] = [
                DerivedJobStatus.PENDING.value,
                current,
            ]
            if job_id:
                claim_values.append(str(job_id))
            claim_values.append(max(1, int(limit)))
            rows = connection.execute(
                """
                SELECT * FROM derived_jobs
                WHERE status = ? AND available_at <= ?
                """ + job_clause + """
                ORDER BY available_at, created_at
                LIMIT ?
                """,
                tuple(claim_values),
            ).fetchall()
            claimed: list[DerivedViewJob] = []
            for row in rows:
                connection.execute(
                    """
                    UPDATE derived_jobs
                    SET status = ?, attempts = attempts + 1,
                        started_at = ?, lease_until = ?, last_error = ''
                    WHERE job_id = ?
                    """,
                    (
                        DerivedJobStatus.RUNNING.value,
                        current,
                        current + max(1, int(lease_ms)) / 1000.0,
                        row["job_id"],
                    ),
                )
                updated = connection.execute(
                    "SELECT * FROM derived_jobs WHERE job_id = ?",
                    (row["job_id"],),
                ).fetchone()
                if updated is not None:
                    claimed.append(_job_from_row(updated))
        return tuple(claimed)

    def complete(self, job_id: str) -> DerivedViewJob:
        now = time.time()
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                UPDATE derived_jobs
                SET status = ?, finished_at = ?, lease_until = 0,
                    last_error = ''
                WHERE job_id = ?
                """,
                (DerivedJobStatus.SUCCEEDED.value, now, str(job_id)),
            )
            row = connection.execute(
                "SELECT * FROM derived_jobs WHERE job_id = ?",
                (str(job_id),),
            ).fetchone()
        if row is None:
            raise DerivedViewRuntimeError(f"未知 Derived View job: {job_id}")
        return _job_from_row(row)

    def fail(
        self,
        job_id: str,
        error: str,
        *,
        retry_delay_ms: int = 1_000,
        max_attempts: int = 5,
    ) -> DerivedViewJob:
        now = time.time()
        with self._lock, self._connection() as connection:
            current = connection.execute(
                "SELECT attempts FROM derived_jobs WHERE job_id = ?",
                (str(job_id),),
            ).fetchone()
            if current is None:
                raise DerivedViewRuntimeError(
                    f"未知 Derived View job: {job_id}")
            status = (
                DerivedJobStatus.DEAD
                if int(current["attempts"]) >= max(1, int(max_attempts))
                else DerivedJobStatus.PENDING
            )
            connection.execute(
                """
                UPDATE derived_jobs
                SET status = ?, available_at = ?, lease_until = 0,
                    last_error = ?
                WHERE job_id = ?
                """,
                (
                    status.value,
                    now + max(0, int(retry_delay_ms)) / 1000.0,
                    str(error or ""),
                    str(job_id),
                ),
            )
            row = connection.execute(
                "SELECT * FROM derived_jobs WHERE job_id = ?",
                (str(job_id),),
            ).fetchone()
        if row is None:
            raise DerivedViewRuntimeError(f"未知 Derived View job: {job_id}")
        return _job_from_row(row)

    def jobs(
        self,
        *,
        view_id: str = "",
        statuses: tuple[DerivedJobStatus | str, ...] = (),
        limit: int = 100,
    ) -> tuple[DerivedViewJob, ...]:
        clauses: list[str] = []
        values: list[object] = []
        if view_id:
            clauses.append("view_id = ?")
            values.append(str(view_id))
        normalized_statuses = tuple(
            DerivedJobStatus(item).value for item in statuses)
        if normalized_statuses:
            clauses.append(
                "status IN (" + ",".join("?" for _ in normalized_statuses) + ")")
            values.extend(normalized_statuses)
        values.append(max(1, int(limit)))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM derived_jobs
                {where}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                tuple(values),
            ).fetchall()
        return tuple(_job_from_row(row) for row in rows)

    def record_read(self, decision: DerivedReadDecision) -> None:
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                INSERT INTO derived_reads (
                    view_id, stale, index_age_ms, consistency_mode, recorded_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    decision.watermark.view_id,
                    int(decision.stale),
                    decision.watermark.index_age_ms,
                    ReadConsistencyMode(decision.mode).value,
                    time.time(),
                ),
            )

    def register_watermark(self, watermark: DerivedViewWatermark) -> None:
        catalog = self.state_object_catalog
        if catalog is None:
            return
        try:
            register_derived_view(catalog, watermark)
        except Exception:
            pass

    def metrics(self, *, view_id: str = "") -> DerivedViewMetrics:
        where_jobs = "WHERE view_id = ?" if view_id else ""
        where_reads = "WHERE view_id = ?" if view_id else ""
        values = (str(view_id),) if view_id else ()
        with self._lock, self._connection() as connection:
            job_rows = connection.execute(
                f"""
                SELECT status, created_at, finished_at
                FROM derived_jobs {where_jobs}
                """,
                values,
            ).fetchall()
            read_rows = connection.execute(
                f"""
                SELECT stale, index_age_ms
                FROM derived_reads {where_reads}
                """,
                values,
            ).fetchall()
        latencies = [
            (float(row["finished_at"]) - float(row["created_at"])) * 1000.0
            for row in job_rows
            if row["status"] == DerivedJobStatus.SUCCEEDED.value
            and float(row["finished_at"]) > 0
        ]
        ages = [float(row["index_age_ms"]) for row in read_rows]
        stale = sum(1 for row in read_rows if bool(row["stale"]))
        total_reads = len(read_rows)
        pending = sum(
            1 for row in job_rows
            if row["status"] in {
                DerivedJobStatus.PENDING.value,
                DerivedJobStatus.RUNNING.value,
            }
        )
        failed = sum(
            1 for row in job_rows
            if row["status"] in {
                DerivedJobStatus.FAILED.value,
                DerivedJobStatus.DEAD.value,
            }
        )
        return DerivedViewMetrics(
            view_id=view_id,
            total_reads=total_reads,
            stale_hits=stale,
            stale_hit_rate=round(
                stale / total_reads if total_reads else 0.0, 4),
            pending_jobs=pending,
            failed_jobs=failed,
            propagation_p50_ms=_percentile(latencies, 0.50),
            propagation_p95_ms=_percentile(latencies, 0.95),
            propagation_p99_ms=_percentile(latencies, 0.99),
            index_age_p95_ms=_percentile(ages, 0.95),
            index_age_p99_ms=_percentile(ages, 0.99),
        )

    def _recover_expired(
        self,
        connection: sqlite3.Connection,
        now: float,
    ) -> None:
        connection.execute(
            """
            UPDATE derived_jobs
            SET status = ?, available_at = ?, lease_until = 0,
                last_error = CASE
                    WHEN last_error = '' THEN 'worker-lease-expired'
                    ELSE last_error END
            WHERE status = ? AND lease_until > 0 AND lease_until < ?
            """,
            (
                DerivedJobStatus.PENDING.value,
                now,
                DerivedJobStatus.RUNNING.value,
                now,
            ),
        )

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS derived_jobs (
                    job_id TEXT PRIMARY KEY,
                    view_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    source_watermark TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL DEFAULT 0,
                    started_at REAL NOT NULL DEFAULT 0,
                    finished_at REAL NOT NULL DEFAULT 0,
                    lease_until REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_derived_jobs_claim
                    ON derived_jobs(status, available_at, created_at);
                CREATE INDEX IF NOT EXISTS idx_derived_jobs_view
                    ON derived_jobs(view_id, created_at);
                CREATE TABLE IF NOT EXISTS derived_reads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    view_id TEXT NOT NULL,
                    stale INTEGER NOT NULL,
                    index_age_ms REAL NOT NULL DEFAULT 0,
                    consistency_mode TEXT NOT NULL,
                    recorded_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_derived_reads_view
                    ON derived_reads(view_id, recorded_at);
            """)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                self.path, timeout=30.0, check_same_thread=False)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA journal_mode = WAL")
            with connection:
                yield connection
        except sqlite3.Error as exc:
            raise DerivedViewRuntimeError(
                f"Derived View runtime store 失败: {exc}") from exc
        finally:
            if connection is not None:
                connection.close()


def _job_from_row(row: sqlite3.Row) -> DerivedViewJob:
    payload = json.loads(row["payload_json"] or "{}")
    return DerivedViewJob(
        job_id=str(row["job_id"]),
        view_id=str(row["view_id"]),
        kind=str(row["kind"]),
        source_watermark=str(row["source_watermark"]),
        idempotency_key=str(row["idempotency_key"]),
        status=str(row["status"]),
        attempts=int(row["attempts"]),
        available_at=float(row["available_at"]),
        created_at=float(row["created_at"]),
        started_at=float(row["started_at"]),
        finished_at=float(row["finished_at"]),
        last_error=str(row["last_error"]),
        payload=payload if isinstance(payload, Mapping) else {},
    )


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(
        len(ordered) - 1,
        int(round((len(ordered) - 1) * fraction)),
    ))
    return round(ordered[index], 4)


__all__ = [
    "DerivedViewRuntimeError",
    "LocalDerivedViewRuntimeStore",
]
