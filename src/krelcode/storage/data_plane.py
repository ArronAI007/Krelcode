"""SQLite-backed catalog for stable cross-plane resource references."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator, Mapping

from ..contracts.architecture import ResourceKind, ResourceRef


class DataPlaneCatalogError(RuntimeError):
    pass


class LocalDataPlaneCatalog:
    def __init__(
        self,
        path: Path,
        *,
        lifecycle_registry: object | None = None,
        metrics_store: object | None = None,
    ) -> None:
        configured = Path(path)
        self.legacy_path = configured
        self.path = (
            configured
            if configured.suffix in {".sqlite3", ".db"}
            else configured.with_suffix(".sqlite3")
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.lifecycle_registry = lifecycle_registry
        self.metrics_store = metrics_store
        self._initialize()
        self._import_legacy_json()

    def put(self, resource: ResourceRef) -> ResourceRef:
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                INSERT INTO resources (
                    ref_id, kind, stable_id, version, generation, digest, uri,
                    task_id, tenant_id, owner_principal_id, storage_backend,
                    content_type, retention, access_scope, created_at,
                    payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ref_id) DO UPDATE SET
                    kind=excluded.kind,
                    stable_id=excluded.stable_id,
                    version=excluded.version,
                    generation=excluded.generation,
                    digest=excluded.digest,
                    uri=excluded.uri,
                    task_id=excluded.task_id,
                    tenant_id=excluded.tenant_id,
                    owner_principal_id=excluded.owner_principal_id,
                    storage_backend=excluded.storage_backend,
                    content_type=excluded.content_type,
                    retention=excluded.retention,
                    access_scope=excluded.access_scope,
                    created_at=excluded.created_at,
                    payload_json=excluded.payload_json
                """,
                (
                    resource.ref_id,
                    ResourceKind(resource.kind).value,
                    resource.stable_id,
                    resource.version,
                    resource.generation,
                    resource.digest,
                    resource.uri,
                    resource.task_id,
                    resource.tenant_id,
                    resource.owner_principal_id,
                    resource.storage_backend,
                    resource.content_type,
                    resource.retention,
                    resource.access_scope,
                    resource.created_at,
                    json.dumps(
                        resource.to_dict(),
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ),
                ),
            )
        self._record_lifecycle(resource)
        return resource

    def get(self, ref_id: str) -> ResourceRef | None:
        with self._lock, self._connection() as connection:
            row = connection.execute(
                "SELECT payload_json FROM resources WHERE ref_id = ?",
                (str(ref_id or ""),),
            ).fetchone()
        return _resource_from_payload(row[0]) if row is not None else None

    def list_for_task(self, task_id: str) -> tuple[ResourceRef, ...]:
        return self.list_scoped(task_id=task_id, limit=1_000_000)

    def list_scoped(
        self,
        *,
        tenant_id: str = "",
        principal_id: str = "",
        project_id: str = "",
        task_id: str = "",
        ref_id: str = "",
        limit: int = 1000,
    ) -> tuple[ResourceRef, ...]:
        clauses: list[str] = []
        values: list[object] = []
        for column, value in (
            ("tenant_id", tenant_id),
            ("owner_principal_id", principal_id),
            ("task_id", task_id),
            ("ref_id", ref_id),
        ):
            if value:
                clauses.append(f"{column} = ?")
                values.append(str(value))
        if project_id:
            clauses.append(
                "json_extract(payload_json, '$.metadata.project_id') = ?")
            values.append(str(project_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(max(1, int(limit)))
        with self._lock, self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT payload_json FROM resources
                {where}
                ORDER BY created_at ASC
                LIMIT ?
                """,
                tuple(values),
            ).fetchall()
        return tuple(
            resource for row in rows
            if (resource := _resource_from_payload(row[0])) is not None
        )

    def verify(self, ref_id: str) -> bool:
        resource = self.get(ref_id)
        if resource is None:
            return False
        raw_path = str(
            resource.metadata.get("local_path")
            or resource.uri.removeprefix("file://")
            or ""
        )
        if raw_path:
            path = Path(raw_path)
            if not path.exists():
                return False
            if path.is_file() and resource.digest:
                return _file_digest(path) == resource.digest
        return True

    def retain(self, ref_id: str, retention: str) -> ResourceRef | None:
        current = self.get(ref_id)
        if current is None:
            return None
        return self.put(replace(current, retention=str(retention or "")))

    def delete(self, ref_id: str) -> bool:
        with self._lock, self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM resources WHERE ref_id = ?",
                (str(ref_id or ""),),
            )
            return cursor.rowcount > 0

    def stats(self) -> dict[str, object]:
        with self._lock, self._connection() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM resources").fetchone()[0]
            by_tenant = {
                str(row[0] or ""): int(row[1])
                for row in connection.execute(
                    """
                    SELECT tenant_id, COUNT(*) FROM resources
                    GROUP BY tenant_id
                    """
                ).fetchall()
            }
        return {
            "total": int(total),
            "by_tenant": by_tenant,
            "database_path": str(self.path),
        }

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS resources (
                    ref_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    stable_id TEXT NOT NULL,
                    version TEXT NOT NULL DEFAULT '',
                    generation INTEGER NOT NULL DEFAULT 0,
                    digest TEXT NOT NULL DEFAULT '',
                    uri TEXT NOT NULL DEFAULT '',
                    task_id TEXT NOT NULL DEFAULT '',
                    tenant_id TEXT NOT NULL DEFAULT '',
                    owner_principal_id TEXT NOT NULL DEFAULT '',
                    storage_backend TEXT NOT NULL DEFAULT '',
                    content_type TEXT NOT NULL DEFAULT '',
                    retention TEXT NOT NULL DEFAULT '',
                    access_scope TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_resources_tenant_created
                    ON resources(tenant_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_resources_task_created
                    ON resources(task_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_resources_owner_created
                    ON resources(owner_principal_id, created_at);
                CREATE INDEX IF NOT EXISTS idx_resources_kind_created
                    ON resources(kind, created_at);
            """)

    def _import_legacy_json(self) -> None:
        if not self.legacy_path.is_file() or self.legacy_path == self.path:
            return
        with self._connection() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM resources").fetchone()[0]
        if int(total) > 0:
            return
        try:
            raw = json.loads(
                self.legacy_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        resources = raw.get("resources") if isinstance(raw, Mapping) else None
        if not isinstance(resources, list):
            return
        for item in resources:
            if not isinstance(item, Mapping):
                continue
            resource = _resource_from_payload(item)
            if resource is not None:
                self.put(resource)

    def _record_lifecycle(self, resource: ResourceRef) -> None:
        register = getattr(self.lifecycle_registry, "put", None)
        if not callable(register):
            return
        try:
            from ..contracts.storage_lifecycle import (
                StorageLifecycleRecord,
                StorageObjectKind,
                StorageRetentionClass,
                StorageScope,
            )

            register(StorageLifecycleRecord(
                object_id=resource.ref_id,
                object_kind=StorageObjectKind.RESOURCE,
                scope=StorageScope(
                    tenant_id=resource.tenant_id,
                    principal_id=resource.owner_principal_id,
                    project_id=str(
                        resource.metadata.get("project_id") or ""),
                    task_id=resource.task_id,
                ),
                digest=resource.digest,
                physical_backend=resource.storage_backend,
                location=resource.uri,
                size_bytes=int(str(
                    resource.metadata.get("size_bytes") or 0)),
                created_at=resource.created_at,
                updated_at=resource.created_at,
                retention_class=StorageRetentionClass(
                    resource.retention or "task"),
                metadata={"kind": str(resource.kind)},
            ))
        except Exception:
            pass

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
            raise DataPlaneCatalogError(
                f"Data Plane Catalog 打开失败: {exc}") from exc
        finally:
            if connection is not None:
                connection.close()


def _resource_from_payload(payload: object) -> ResourceRef | None:
    try:
        raw = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(raw, Mapping):
            return None
        return ResourceRef(
            ref_id=str(raw.get("ref_id") or ""),
            kind=str(raw.get("kind") or "other"),
            stable_id=str(raw.get("stable_id") or ""),
            version=str(raw.get("version") or ""),
            generation=int(str(raw.get("generation") or 0)),
            digest=str(raw.get("digest") or ""),
            uri=str(raw.get("uri") or ""),
            task_id=str(raw.get("task_id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            owner_principal_id=str(
                raw.get("owner_principal_id") or ""),
            storage_backend=str(raw.get("storage_backend") or ""),
            content_type=str(raw.get("content_type") or ""),
            retention=str(raw.get("retention") or ""),
            access_scope=str(raw.get("access_scope") or ""),
            created_at=float(str(raw.get("created_at") or 0.0)),
            metadata=(
                dict(raw["metadata"])
                if isinstance(raw.get("metadata"), Mapping) else {}
            ),
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


__all__ = ["DataPlaneCatalogError", "LocalDataPlaneCatalog"]
