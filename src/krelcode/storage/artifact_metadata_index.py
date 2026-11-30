"""SQLite metadata index for scoped Artifact queries."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from ..contracts.artifact import ArtifactRef, ArtifactStatus


class ArtifactMetadataIndexError(RuntimeError):
    pass


class LocalArtifactMetadataIndex:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def upsert(self, ref: ArtifactRef) -> None:
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, tenant_id, principal_id, project_id,
                    task_id, status, retention_class, media_type, size_bytes,
                    created_at, expires_at, last_accessed_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(artifact_id) DO UPDATE SET
                    tenant_id=excluded.tenant_id,
                    principal_id=excluded.principal_id,
                    project_id=excluded.project_id,
                    task_id=excluded.task_id,
                    status=excluded.status,
                    retention_class=excluded.retention_class,
                    media_type=excluded.media_type,
                    size_bytes=excluded.size_bytes,
                    created_at=excluded.created_at,
                    expires_at=excluded.expires_at,
                    last_accessed_at=excluded.last_accessed_at,
                    payload_json=excluded.payload_json
                """,
                (
                    ref.artifact_id,
                    ref.tenant_id,
                    ref.principal_id,
                    ref.project_id,
                    ref.task_id,
                    ArtifactStatus(ref.status).value,
                    str(ref.retention_class),
                    ref.media_type,
                    ref.size,
                    ref.created_at,
                    ref.expires_at,
                    ref.last_accessed_at,
                    json.dumps(
                        ref.as_dict(),
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ),
                ),
            )

    def delete(self, artifact_id: str) -> bool:
        with self._lock, self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM artifacts WHERE artifact_id = ?",
                (str(artifact_id or ""),),
            )
            return cursor.rowcount > 0

    def get(self, artifact_id: str) -> ArtifactRef | None:
        with self._lock, self._connection() as connection:
            row = connection.execute(
                "SELECT payload_json FROM artifacts WHERE artifact_id = ?",
                (str(artifact_id or ""),),
            ).fetchone()
        return _ref_from_payload(row[0]) if row is not None else None

    def touch(
        self,
        artifact_id: str,
        *,
        at: float | None = None,
    ) -> ArtifactRef | None:
        current = self.get(artifact_id)
        if current is None:
            return None
        updated = ArtifactRef.from_dict({
            **current.as_dict(),
            "last_accessed_at": time.time() if at is None else float(at),
        })
        self.upsert(updated)
        return updated

    def list(
        self,
        *,
        limit: int = 100,
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        task_id: str = "",
        status: ArtifactStatus | str | None = None,
    ) -> tuple[ArtifactRef, ...]:
        clauses: list[str] = []
        values: list[object] = []
        for column, value in (
            ("tenant_id", tenant_id),
            ("principal_id", principal_id),
            ("project_id", project_id),
            ("task_id", task_id),
        ):
            if value:
                clauses.append(f"{column} = ?")
                values.append(str(value))
        if status is not None:
            clauses.append("status = ?")
            values.append(ArtifactStatus(status).value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(max(1, int(limit)))
        with self._lock, self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT payload_json FROM artifacts
                {where}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                tuple(values),
            ).fetchall()
        return tuple(
            ref for row in rows
            if (ref := _ref_from_payload(row[0])) is not None
        )

    def rebuild(self, refs: Sequence[ArtifactRef]) -> int:
        with self._lock, self._connection() as connection:
            connection.execute("DELETE FROM artifacts")
        for ref in refs:
            self.upsert(ref)
        return len(refs)

    def rebuild_from_metadata_directory(
        self,
        metadata_directory: Path,
    ) -> int:
        refs: list[ArtifactRef] = []
        for path in Path(metadata_directory).glob("*.json"):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, Mapping):
                    refs.append(ArtifactRef.from_dict(raw))
            except (
                OSError, json.JSONDecodeError, TypeError, ValueError,
            ):
                continue
        return self.rebuild(refs)

    def counts(self) -> dict[str, int]:
        with self._lock, self._connection() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM artifacts").fetchone()[0]
            by_status = {
                str(row[0]): int(row[1])
                for row in connection.execute(
                    "SELECT status, COUNT(*) FROM artifacts GROUP BY status"
                ).fetchall()
            }
        return {"total": int(total), **by_status}

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT '',
                    principal_id TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    retention_class TEXT NOT NULL,
                    media_type TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL DEFAULT 0,
                    expires_at REAL,
                    last_accessed_at REAL NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_artifacts_tenant_created
                    ON artifacts(tenant_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_artifacts_project_created
                    ON artifacts(project_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_artifacts_task_created
                    ON artifacts(task_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_artifacts_status_created
                    ON artifacts(status, created_at DESC);
            """)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                self.path,
                timeout=30.0,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            with connection:
                yield connection
        except sqlite3.Error as exc:
            raise ArtifactMetadataIndexError(
                f"Artifact Metadata Index 打开失败: {exc}") from exc
        finally:
            if connection is not None:
                connection.close()


def _ref_from_payload(payload: object) -> ArtifactRef | None:
    try:
        raw = json.loads(str(payload))
        return ArtifactRef.from_dict(raw) if isinstance(raw, Mapping) else None
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


__all__ = [
    "ArtifactMetadataIndexError",
    "LocalArtifactMetadataIndex",
]
