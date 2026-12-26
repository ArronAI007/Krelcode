"""Persistent deletion gates for project, user and session memory."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Iterator, Mapping, Sequence

from krelcode.contracts.state_objects import DeletionMode
from .memory_models import MemoryEntry, MemoryScope, coerce_memory_scope
from .memory_utils import memory_digest


class MemoryTombstoneBlocked(RuntimeError):
    """A write was rejected because it matches a durable memory tombstone."""

    def __init__(
        self,
        memory_id: str,
        *,
        scope: str = "",
        tombstone_ids: Sequence[str] = (),
    ) -> None:
        self.memory_id = str(memory_id or "")
        self.scope = str(scope or "")
        self.tombstone_ids = tuple(
            str(item) for item in tombstone_ids if str(item).strip())
        suffix = (
            f" ({', '.join(self.tombstone_ids)})"
            if self.tombstone_ids else ""
        )
        super().__init__(
            f"Memory 已被 Tombstone 阻止重建: {self.memory_id}{suffix}")


@dataclass(frozen=True)
class MemoryTombstone:
    """A durable, auditable record of one deleted memory identity."""

    tombstone_id: str
    memory_id: str
    scope: MemoryScope | str
    content_digest: str = ""
    source_event_id: str = ""
    deleted_at: float = field(default_factory=time.time)
    mode: DeletionMode | str = DeletionMode.TOMBSTONE
    reason: str = ""
    policy_version: str = ""
    tenant_id: str = ""
    project_id: str = ""
    session_id: str = ""
    derived_ids: tuple[str, ...] = ()
    legal_hold: bool = False
    evidence: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in (
            "tombstone_id", "memory_id", "content_digest",
            "source_event_id", "reason", "policy_version", "tenant_id",
            "project_id", "session_id",
        ):
            object.__setattr__(
                self, name, str(getattr(self, name) or "").strip())
        if not self.tombstone_id or not self.memory_id:
            raise ValueError("MemoryTombstone 缺少 tombstone_id/memory_id")
        object.__setattr__(self, "scope", coerce_memory_scope(self.scope))
        object.__setattr__(self, "mode", DeletionMode(self.mode))
        object.__setattr__(
            self, "deleted_at", max(0.0, float(self.deleted_at)))
        object.__setattr__(
            self,
            "derived_ids",
            tuple(dict.fromkeys(
                str(item).strip() for item in self.derived_ids
                if str(item).strip()
            )),
        )
        object.__setattr__(self, "legal_hold", bool(self.legal_hold))
        object.__setattr__(
            self, "evidence", MappingProxyType(dict(self.evidence)))

    def matches(self, entry: MemoryEntry) -> bool:
        """Match the stable identity and the content/source fallback."""
        if self.scope is not coerce_memory_scope(entry.scope):
            return False
        digest = memory_digest(entry.text)
        source_event_id = str(entry.source_event_id or "")
        if (
            self.memory_id == entry.id
            and (
                not self.content_digest
                or self.content_digest == digest
            )
            and (
                not self.source_event_id
                or not source_event_id
                or self.source_event_id == source_event_id
            )
        ):
            return True
        # Import/rebuild paths may preserve text while assigning a new
        # surrogate id. The digest plus source provenance is the safe
        # content-level fallback; a different explicit source event is not
        # blocked because it may represent new independent evidence.
        if self.content_digest and self.content_digest == digest:
            return (
                not self.source_event_id
                or not source_event_id
                or self.source_event_id == source_event_id
            )
        return False

    def to_dict(self) -> dict[str, object]:
        return {
            "tombstone_id": self.tombstone_id,
            "memory_id": self.memory_id,
            "scope": MemoryScope(self.scope).value,
            "content_digest": self.content_digest,
            "source_event_id": self.source_event_id,
            "deleted_at": self.deleted_at,
            "mode": DeletionMode(self.mode).value,
            "reason": self.reason,
            "policy_version": self.policy_version,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "session_id": self.session_id,
            "derived_ids": list(self.derived_ids),
            "legal_hold": self.legal_hold,
            "evidence": dict(self.evidence),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MemoryTombstone":
        derived_ids = raw.get("derived_ids")
        evidence = raw.get("evidence")
        return cls(
            tombstone_id=str(raw.get("tombstone_id") or ""),
            memory_id=str(raw.get("memory_id") or ""),
            scope=str(raw.get("scope") or MemoryScope.PROJECT.value),
            content_digest=str(raw.get("content_digest") or ""),
            source_event_id=str(raw.get("source_event_id") or ""),
            deleted_at=float(str(raw.get("deleted_at") or 0.0)),
            mode=str(raw.get("mode") or DeletionMode.TOMBSTONE.value),
            reason=str(raw.get("reason") or ""),
            policy_version=str(raw.get("policy_version") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            project_id=str(raw.get("project_id") or ""),
            session_id=str(raw.get("session_id") or ""),
            derived_ids=(
                tuple(str(item) for item in derived_ids)
                if isinstance(derived_ids, (list, tuple)) else ()
            ),
            legal_hold=bool(raw.get("legal_hold", False)),
            evidence=(
                dict(evidence) if isinstance(evidence, Mapping) else {}
            ),
        )


class LocalMemoryTombstoneRegistry:
    """SQLite-backed deletion gate shared by all local memory paths.

    Project and session tombstones live beside the project memory file.
    User-scope tombstones live beside the user memory file so a deletion in
    one workspace also blocks reintroduction in another workspace.
    """

    def __init__(
        self,
        project_path: Path,
        *,
        user_path: Path | None = None,
    ) -> None:
        self.project_path = Path(project_path)
        self.user_path = Path(user_path) if user_path is not None else None
        self._lock = threading.RLock()
        self._paths: dict[MemoryScope, Path] = {
            MemoryScope.PROJECT: self.project_path.parent / "tombstones.sqlite3",
            MemoryScope.SESSION: self.project_path.parent / "tombstones.sqlite3",
        }
        if self.user_path is not None:
            self._paths[MemoryScope.USER] = (
                self.user_path.parent / "tombstones.sqlite3")
        else:
            self._paths[MemoryScope.USER] = self._paths[MemoryScope.PROJECT]
        self._initialized: set[Path] = set()

    def register_entry(
        self,
        entry: MemoryEntry,
        *,
        mode: DeletionMode | str = DeletionMode.TOMBSTONE,
        reason: str = "",
        policy_version: str = "",
        derived_ids: Sequence[str] = (),
        legal_hold: bool = False,
        evidence: Mapping[str, object] | None = None,
    ) -> MemoryTombstone:
        scope = coerce_memory_scope(entry.scope)
        asset = entry.asset
        tombstone = MemoryTombstone(
            tombstone_id=f"memtomb-{uuid.uuid4().hex[:16]}",
            memory_id=entry.id,
            scope=scope,
            content_digest=(
                str(asset.content_digest)
                if asset is not None and asset.content_digest
                else memory_digest(entry.text)
            ),
            source_event_id=str(entry.source_event_id or ""),
            deleted_at=time.time(),
            mode=mode,
            reason=reason,
            policy_version=policy_version,
            tenant_id=str(asset.tenant_id if asset is not None else ""),
            project_id=str(asset.project_id if asset is not None else ""),
            session_id=str(asset.session_id if asset is not None else ""),
            derived_ids=tuple(derived_ids),
            legal_hold=legal_hold,
            evidence=evidence or {},
        )
        return self.register(tombstone)

    def register(self, tombstone: MemoryTombstone) -> MemoryTombstone:
        path = self._ensure_initialized_for(tombstone.scope)
        with self._lock, self._connection(path) as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM memory_tombstones
                WHERE memory_id = ? AND scope = ? AND content_digest = ?
                  AND source_event_id = ?
                LIMIT 1
                """,
                (
                    tombstone.memory_id,
                    MemoryScope(tombstone.scope).value,
                    tombstone.content_digest,
                    tombstone.source_event_id,
                ),
            ).fetchone()
            if row is not None:
                try:
                    return MemoryTombstone.from_dict(
                        json.loads(str(row[0])))
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
            connection.execute(
                """
                INSERT OR IGNORE INTO memory_tombstones (
                    tombstone_id, memory_id, scope, content_digest,
                    source_event_id, deleted_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tombstone.tombstone_id,
                    tombstone.memory_id,
                    MemoryScope(tombstone.scope).value,
                    tombstone.content_digest,
                    tombstone.source_event_id,
                    tombstone.deleted_at,
                    json.dumps(
                        tombstone.to_dict(),
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                ),
            )
        return tombstone

    def contains(self, entry: MemoryEntry) -> bool:
        return bool(self.find_blocking(entry))

    def find_blocking(self, entry: MemoryEntry) -> tuple[MemoryTombstone, ...]:
        scope = coerce_memory_scope(entry.scope)
        path = self._ensure_initialized_for(scope)
        records = self._records(path, scope=scope)
        return tuple(item for item in records if item.matches(entry))

    def contains_id(
        self,
        memory_id: str,
        *,
        scope: MemoryScope | str | None = None,
    ) -> bool:
        target = str(memory_id or "").strip()
        if not target:
            return False
        scopes = (
            (coerce_memory_scope(scope),)
            if scope is not None else tuple(MemoryScope)
        )
        return any(
            item.memory_id == target
            for item in self.records(scopes=scopes)
        )

    def records(
        self,
        *,
        scopes: Sequence[MemoryScope | str] | None = None,
    ) -> tuple[MemoryTombstone, ...]:
        selected = (
            tuple(coerce_memory_scope(item) for item in scopes)
            if scopes is not None else tuple(MemoryScope)
        )
        paths = tuple(dict.fromkeys(
            self._ensure_initialized_for(scope) for scope in selected))
        records: dict[str, MemoryTombstone] = {}
        for path in paths:
            for item in self._records(path):
                if item.scope in selected:
                    records[item.tombstone_id] = item
        return tuple(sorted(
            records.values(),
            key=lambda item: (item.deleted_at, item.tombstone_id),
        ))

    def _path_for(self, scope: MemoryScope | str) -> Path:
        return self._paths[coerce_memory_scope(scope)]

    def _ensure_initialized_for(self, scope: MemoryScope | str) -> Path:
        normalized = coerce_memory_scope(scope)
        candidates = [self._path_for(normalized)]
        if normalized is MemoryScope.USER:
            candidates.append(self._path_for(MemoryScope.PROJECT))
        last_error: Exception | None = None
        for path in candidates:
            if path in self._initialized:
                return path
            try:
                self._initialize(path)
                self._initialized.add(path)
                return path
            except (OSError, sqlite3.Error) as exc:
                last_error = exc
        raise OSError(
            f"Memory Tombstone Registry 不可用: {last_error}")

    def _records(
        self,
        path: Path,
        *,
        scope: MemoryScope | None = None,
    ) -> tuple[MemoryTombstone, ...]:
        query = "SELECT payload_json FROM memory_tombstones"
        values: tuple[object, ...] = ()
        if scope is not None:
            query += " WHERE scope = ?"
            values = (scope.value,)
        with self._lock, self._connection(path) as connection:
            rows = connection.execute(query, values).fetchall()
        records: list[MemoryTombstone] = []
        for row in rows:
            try:
                records.append(MemoryTombstone.from_dict(
                    json.loads(str(row[0]))))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        return tuple(records)

    def _initialize(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection(path) as connection:
            try:
                connection.execute("PRAGMA journal_mode = WAL")
            except sqlite3.OperationalError:
                pass
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS memory_tombstones (
                    tombstone_id TEXT PRIMARY KEY,
                    memory_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    content_digest TEXT NOT NULL DEFAULT '',
                    source_event_id TEXT NOT NULL DEFAULT '',
                    deleted_at REAL NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memory_tombstones_scope
                    ON memory_tombstones(scope, deleted_at);
                CREATE INDEX IF NOT EXISTS idx_memory_tombstones_identity
                    ON memory_tombstones(memory_id, scope);
            """)

    @contextmanager
    def _connection(self, path: Path) -> Iterator[sqlite3.Connection]:
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(path, timeout=30.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            with connection:
                yield connection
        finally:
            if connection is not None:
                connection.close()


__all__ = [
    "LocalMemoryTombstoneRegistry",
    "MemoryTombstone",
    "MemoryTombstoneBlocked",
]
