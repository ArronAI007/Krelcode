"""SQLite metadata index over authoritative memory JSONL files."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Mapping, Sequence

from ..contracts.asset import AssetEnvelope
from .memory_models import (
    MemoryClass,
    MemoryEntry,
    MemoryKind,
    MemoryOrigin,
    MemoryReviewState,
    MemoryScope,
    MemoryStabilityLayer,
    MemoryType,
)


class MemoryMetadataIndexError(RuntimeError):
    pass


class LocalMemoryMetadataIndex:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def upsert(self, entry: MemoryEntry) -> None:
        asset = entry.asset
        with self._lock, self._connection() as connection:
            connection.execute(
                """
                INSERT INTO memories (
                    id, scope, kind, memory_type, memory_class, origin,
                    stability_layer, review_state, pinned, confidence,
                    tenant_id, principal_id, organization_id, project_id,
                    session_id, created_at, updated_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                          ?)
                ON CONFLICT(id) DO UPDATE SET
                    scope=excluded.scope,
                    kind=excluded.kind,
                    memory_type=excluded.memory_type,
                    memory_class=excluded.memory_class,
                    origin=excluded.origin,
                    stability_layer=excluded.stability_layer,
                    review_state=excluded.review_state,
                    pinned=excluded.pinned,
                    confidence=excluded.confidence,
                    tenant_id=excluded.tenant_id,
                    principal_id=excluded.principal_id,
                    organization_id=excluded.organization_id,
                    project_id=excluded.project_id,
                    session_id=excluded.session_id,
                    created_at=excluded.created_at,
                    updated_at=excluded.updated_at,
                    payload_json=excluded.payload_json
                """,
                (
                    entry.id,
                    MemoryScope(entry.scope).value,
                    MemoryKind(entry.kind).value,
                    MemoryType(entry.memory_type).value,
                    MemoryClass(entry.memory_class).value,
                    MemoryOrigin(entry.origin).value,
                    MemoryStabilityLayer(entry.stability_layer).value,
                    MemoryReviewState(entry.review_state).value,
                    int(entry.pinned),
                    entry.confidence,
                    str(asset.tenant_id if asset is not None else ""),
                    str(asset.user_id if asset is not None else ""),
                    str(asset.organization_id if asset is not None else ""),
                    str(asset.project_id if asset is not None else ""),
                    str(asset.session_id if asset is not None else ""),
                    _timestamp(entry.created_at),
                    _timestamp(entry.updated_at),
                    json.dumps(
                        entry.as_record(),
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                    ),
                ),
            )

    def delete(self, memory_id: str) -> bool:
        with self._lock, self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM memories WHERE id = ?",
                (str(memory_id or ""),),
            )
            return cursor.rowcount > 0

    def list(
        self,
        *,
        scopes: Sequence[MemoryScope | str] = (),
        origins: Sequence[MemoryOrigin | str] = (),
        stability_layers: Sequence[MemoryStabilityLayer | str] = (),
        review_states: Sequence[MemoryReviewState | str] = (),
        tenant_id: str = "",
        principal_id: str = "",
        organization_id: str = "",
        project_id: str = "",
        session_id: str = "",
        limit: int = 10_000,
    ) -> tuple[MemoryEntry, ...]:
        clauses: list[str] = []
        values: list[object] = []
        for column, raw_values, converter in (
            ("scope", scopes, MemoryScope),
            ("origin", origins, MemoryOrigin),
            ("stability_layer", stability_layers, MemoryStabilityLayer),
            ("review_state", review_states, MemoryReviewState),
        ):
            normalized = tuple(converter(item).value for item in raw_values)
            if normalized:
                placeholders = ",".join("?" for _ in normalized)
                clauses.append(f"{column} IN ({placeholders})")
                values.extend(normalized)
        for column, value in (
            ("tenant_id", tenant_id),
            ("principal_id", principal_id),
            ("organization_id", organization_id),
            ("project_id", project_id),
            ("session_id", session_id),
        ):
            if value:
                clauses.append(f"{column} = ?")
                values.append(str(value))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(max(0, int(limit)) or 1_000_000)
        with self._lock, self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT payload_json FROM memories
                {where}
                ORDER BY pinned DESC, updated_at DESC
                LIMIT ?
                """,
                tuple(values),
            ).fetchall()
        return tuple(
            entry for row in rows
            if (entry := _entry_from_payload(row[0])) is not None
        )

    def rebuild(
        self,
        entries: Iterable[MemoryEntry],
        *,
        tombstone_registry: object | None = None,
    ) -> int:
        count = 0
        with self._lock, self._connection() as connection:
            connection.execute("DELETE FROM memories")
        for entry in entries:
            if _tombstoned(entry, tombstone_registry):
                continue
            self.upsert(entry)
            count += 1
        return count

    def rebuild_from_files(
        self,
        paths: Iterable[Path],
        *,
        tombstone_registry: object | None = None,
    ) -> int:
        entries = self._entries_from_files(
            paths, tombstone_registry=tombstone_registry)
        return self.rebuild(
            entries, tombstone_registry=tombstone_registry)

    def upsert_file(
        self,
        path: Path,
        *,
        tombstone_registry: object | None = None,
    ) -> int:
        entries = self._entries_from_files(
            (Path(path),), tombstone_registry=tombstone_registry)
        for entry in entries:
            self.upsert(entry)
        return len(entries)

    def _entries_from_files(
        self,
        paths: Iterable[Path],
        *,
        tombstone_registry: object | None = None,
    ) -> tuple[MemoryEntry, ...]:
        entries: list[MemoryEntry] = []
        for path in paths:
            try:
                lines = Path(path).read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    raw = json.loads(line)
                    entry = _entry_from_payload(raw)
                    if (
                        entry is not None
                        and not _tombstoned(entry, tombstone_registry)
                    ):
                        entries.append(entry)
                except json.JSONDecodeError:
                    continue
        return tuple(entries)

    def counts(self) -> dict[str, int]:
        with self._lock, self._connection() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM memories").fetchone()[0]
            by_scope = {
                str(row[0]): int(row[1])
                for row in connection.execute(
                    "SELECT scope, COUNT(*) FROM memories GROUP BY scope"
                ).fetchall()
            }
        return {"total": int(total), **by_scope}

    def _initialize(self) -> None:
        with self._connection() as connection:
            try:
                connection.execute("PRAGMA journal_mode = WAL")
            except sqlite3.OperationalError:
                pass
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    memory_type TEXT NOT NULL,
                    memory_class TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    stability_layer TEXT NOT NULL,
                    review_state TEXT NOT NULL,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0,
                    tenant_id TEXT NOT NULL DEFAULT '',
                    principal_id TEXT NOT NULL DEFAULT '',
                    organization_id TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memories_scope_updated
                    ON memories(scope, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_memories_project_updated
                    ON memories(project_id, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_memories_stability
                    ON memories(stability_layer, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_memories_origin
                    ON memories(origin, updated_at DESC);
            """)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(self.path, timeout=30.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA synchronous = NORMAL")
            with connection:
                yield connection
        except sqlite3.Error as exc:
            raise MemoryMetadataIndexError(
                f"Memory Metadata Index 打开失败: {exc}") from exc
        finally:
            if connection is not None:
                connection.close()


def _entry_from_payload(payload: object) -> MemoryEntry | None:
    try:
        raw = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(raw, Mapping):
            return None
        metadata = raw.get("metadata")
        asset = raw.get("asset")
        return MemoryEntry(
            id=str(raw.get("id") or ""),
            text=str(raw.get("text") or ""),
            created_at=str(raw.get("created_at") or ""),
            scope=str(raw.get("scope") or "project"),
            kind=str(raw.get("kind") or "note"),
            source=str(raw.get("source") or "manual"),
            tags=tuple(
                str(item) for item in raw.get("tags", ())
                if str(item).strip()
            ) if isinstance(raw.get("tags"), (list, tuple)) else (),
            updated_at=str(raw.get("updated_at") or ""),
            metadata=(
                dict(metadata) if isinstance(metadata, Mapping) else {}),
            pinned=bool(raw.get("pinned", False)),
            memory_type=str(raw.get("memory_type") or "reference"),
            origin=str(raw.get("origin") or "unspecified"),
            stability_layer=str(
                raw.get("stability_layer") or "unspecified"),
            topic=str(raw.get("topic") or ""),
            why=str(raw.get("why") or ""),
            how_to_apply=str(raw.get("how_to_apply") or ""),
            revision=max(1, int(str(raw.get("revision") or 1))),
            writer_id=str(raw.get("writer_id") or ""),
            memory_class=str(raw.get("memory_class") or "semantic"),
            last_verified_at=str(raw.get("last_verified_at") or ""),
            last_used_at=str(raw.get("last_used_at") or ""),
            use_count=max(0, int(str(raw.get("use_count") or 0))),
            success_count=max(
                0, int(str(raw.get("success_count") or 0))),
            failure_count=max(
                0, int(str(raw.get("failure_count") or 0))),
            last_outcome=str(raw.get("last_outcome") or ""),
            confidence=float(str(raw.get("confidence") or 0.5)),
            applicability=str(raw.get("applicability") or ""),
            source_event_id=str(raw.get("source_event_id") or ""),
            conflict_ids=tuple(
                str(item) for item in raw.get("conflict_ids", ())
                if str(item).strip()
            ) if isinstance(raw.get("conflict_ids"), (list, tuple)) else (),
            supersedes=tuple(
                str(item) for item in raw.get("supersedes", ())
                if str(item).strip()
            ) if isinstance(raw.get("supersedes"), (list, tuple)) else (),
            review_state=str(raw.get("review_state") or "active"),
            lifecycle_status=str(raw.get("lifecycle_status") or "active"),
            asset=(
                AssetEnvelope.from_dict(asset)
                if isinstance(asset, Mapping) else None
            ),
        )
    except (TypeError, ValueError, KeyError):
        return None


def _timestamp(value: str) -> float:
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError):
        return 0.0


def _tombstoned(
    entry: MemoryEntry,
    registry: object | None,
) -> bool:
    contains = getattr(registry, "contains", None)
    if not callable(contains):
        return False
    try:
        return bool(contains(entry))
    except Exception:
        # A broken deletion gate must not allow a rebuild to resurrect
        # deleted content.
        return True


__all__ = ["LocalMemoryMetadataIndex", "MemoryMetadataIndexError"]
