"""Atomic typed business-document store with baseline and field patches."""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator, Mapping

from ..contracts.business_document import (
    BusinessDocument,
    BusinessDocumentMigration,
    BusinessDocumentPatch,
    BusinessDocumentSchema,
)
from ..core.durable_files import atomic_write_text


class BusinessDocumentStoreError(RuntimeError):
    pass


class BusinessDocumentConflict(BusinessDocumentStoreError):
    pass


class BusinessDocumentPermissionError(BusinessDocumentStoreError):
    pass


class BusinessDocumentSchemaError(BusinessDocumentStoreError):
    pass


class LocalBusinessDocumentStore:
    VERSION = 1
    COMPACT_AFTER_PATCHES = 16

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._schemas: dict[str, BusinessDocumentSchema] = {}
        self._migrations: dict[
            tuple[str, int], BusinessDocumentMigration
        ] = {}
        self._records: dict[str, dict[str, object]] = {}
        self._load()

    def register_schema(self, schema: BusinessDocumentSchema) -> None:
        existing = self._schemas.get(schema.kind)
        if existing is not None and existing != schema:
            raise BusinessDocumentSchemaError(
                f"Document schema 已注册且内容不同: {schema.kind}")
        self._schemas[schema.kind] = schema

    def register_migration(
        self,
        migration: BusinessDocumentMigration,
    ) -> None:
        key = (migration.kind, migration.from_version)
        existing = self._migrations.get(key)
        if existing is not None and existing != migration:
            raise BusinessDocumentSchemaError(
                "Document migration 已注册且内容不同: "
                f"{migration.kind}:{migration.from_version}")
        self._migrations[key] = migration

    def create(self, document: BusinessDocument) -> BusinessDocument:
        schema = self._require_schema(document.kind)
        if document.schema_version != schema.current_version:
            raise BusinessDocumentSchemaError(
                f"新 Document 必须使用 schema {schema.current_version}")
        if schema.owner and document.owner != schema.owner:
            raise BusinessDocumentPermissionError(
                f"Document owner 必须是 {schema.owner}")
        with self._file_lock():
            self._reload()
            if document.document_id in self._records:
                raise BusinessDocumentConflict(
                    f"Document 已存在: {document.document_id}")
            self._records[document.document_id] = {
                "base": document.to_dict(),
                "patches": [],
                "applied_patch_ids": [],
            }
            self._save()
            return document

    def get(self, document_id: str) -> BusinessDocument | None:
        self._reload()
        record = self._records.get(str(document_id or ""))
        if record is None:
            return None
        document = self._materialize(record)
        schema = self._schemas.get(document.kind)
        if schema is None or schema.current_version <= document.schema_version:
            return document
        data, version = self._migrate(
            document.kind,
            document.schema_version,
            schema.current_version,
            document.data,
        )
        return replace(
            document,
            data=data,
            schema_version=version,
        )

    def list(self) -> tuple[BusinessDocument, ...]:
        self._reload()
        return tuple(
            self._materialize_current(self._records[key])
            for key in sorted(self._records)
        )

    def commit(self, patch: BusinessDocumentPatch) -> BusinessDocument:
        with self._file_lock():
            self._reload()
            record = self._records.get(patch.document_id)
            if record is None:
                raise BusinessDocumentConflict(
                    f"Document 不存在: {patch.document_id}")
            applied_patch_ids = _sequence(record.get("applied_patch_ids"))
            if patch.patch_id in applied_patch_ids:
                return self._materialize_current(record)
            current = self._materialize(record)
            if current.generation != patch.expected_generation:
                raise BusinessDocumentConflict(
                    "Document generation 冲突: "
                    f"{current.generation} != {patch.expected_generation}")
            schema = self._require_schema(current.kind)
            if patch.schema_version != schema.current_version:
                raise BusinessDocumentSchemaError(
                    "Document patch schema 必须与当前 schema 一致: "
                    f"{patch.schema_version} != {schema.current_version}")
            allowed = {current.owner, *schema.write_principals}
            if not patch.actor_id or patch.actor_id not in allowed:
                raise BusinessDocumentPermissionError(
                    f"{patch.actor_id} 无权更新 {current.document_id}")
            migrated, version = self._migrate(
                current.kind,
                current.schema_version,
                schema.current_version,
                current.data,
            )
            updated = BusinessDocument(
                document_id=current.document_id,
                kind=current.kind,
                schema_version=version,
                generation=current.generation + 1,
                data=patch.apply(migrated),
                owner=current.owner,
                session_id=current.session_id,
                task_ids=current.task_ids,
                created_at=current.created_at,
                updated_at=time.time(),
                metadata={
                    **dict(current.metadata),
                    **dict(patch.metadata),
                },
            )
            patches = record.get("patches")
            patch_records = (
                list(patches) if isinstance(patches, list) else [])
            patch_records.append(patch.to_dict())
            if len(patch_records) > self.COMPACT_AFTER_PATCHES:
                record = {
                    "base": updated.to_dict(),
                    "patches": [],
                    "applied_patch_ids": [
                        *applied_patch_ids, patch.patch_id],
                }
            else:
                record = {
                    **record,
                    "patches": patch_records,
                    "applied_patch_ids": [
                        *applied_patch_ids, patch.patch_id],
                }
            self._records[updated.document_id] = record
            self._save()
            return updated

    def patch_applied(self, document_id: str, patch_id: str) -> bool:
        self._reload()
        record = self._records.get(str(document_id or ""))
        return (
            patch_id in _sequence(record.get("applied_patch_ids"))
            if isinstance(record, Mapping) else False
        )

    def _materialize(
        self,
        record: Mapping[str, object] | None,
    ) -> BusinessDocument:
        if not isinstance(record, Mapping):
            raise BusinessDocumentStoreError("Document record 无效")
        base = record.get("base")
        if not isinstance(base, Mapping):
            raise BusinessDocumentStoreError("Document baseline 缺失")
        document = BusinessDocument.from_dict(base)
        patches = record.get("patches")
        if not isinstance(patches, list):
            return document
        data = dict(document.data)
        generation = document.generation
        updated_at = document.updated_at
        for raw in patches:
            if not isinstance(raw, Mapping):
                continue
            patch = BusinessDocumentPatch(
                document_id=str(raw.get("document_id") or ""),
                expected_generation=int(str(
                    raw.get("expected_generation") or 0)),
                schema_version=int(str(
                    raw.get("schema_version") or document.schema_version)),
                set_fields=_mapping(raw.get("set_fields")),
                delete_fields=_sequence(raw.get("delete_fields")),
                actor_id=str(raw.get("actor_id") or ""),
                task_id=str(raw.get("task_id") or ""),
                patch_id=str(raw.get("patch_id") or ""),
                metadata=_mapping(raw.get("metadata")),
            )
            if patch.expected_generation != generation:
                raise BusinessDocumentStoreError(
                    f"Document patch chain 断裂: {document.document_id}")
            data = patch.apply(data)
            generation += 1
        return replace(
            document,
            generation=generation,
            data=data,
            updated_at=updated_at,
        )

    def _materialize_current(
        self,
        record: Mapping[str, object],
    ) -> BusinessDocument:
        document = self._materialize(record)
        schema = self._schemas.get(document.kind)
        if schema is None or schema.current_version <= document.schema_version:
            return document
        data, version = self._migrate(
            document.kind,
            document.schema_version,
            schema.current_version,
            document.data,
        )
        return replace(document, data=data, schema_version=version)

    def _migrate(
        self,
        kind: str,
        from_version: int,
        to_version: int,
        data: Mapping[str, object],
    ) -> tuple[Mapping[str, object], int]:
        current = data
        version = from_version
        while version < to_version:
            migration = self._migrations.get((kind, version))
            if migration is None:
                raise BusinessDocumentSchemaError(
                    f"缺少 Document migration: {kind}:{version}")
            migrated = migration.migrate(current)
            if not isinstance(migrated, Mapping):
                raise BusinessDocumentSchemaError(
                    f"Document migration 返回值无效: {kind}:{version}")
            current = mapping_copy(migrated)
            version = migration.to_version
        return current, version

    def _require_schema(self, kind: str) -> BusinessDocumentSchema:
        schema = self._schemas.get(str(kind or ""))
        if schema is None:
            raise BusinessDocumentSchemaError(
                f"Document schema 未注册: {kind}")
        return schema

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise BusinessDocumentStoreError(
                f"读取 BusinessDocument store 失败: {exc}") from exc
        values = raw.get("documents") if isinstance(raw, Mapping) else None
        if not isinstance(values, list):
            return
        for item in values:
            if not isinstance(item, Mapping):
                continue
            base = item.get("base")
            if not isinstance(base, Mapping):
                continue
            try:
                document = BusinessDocument.from_dict(base)
            except (TypeError, ValueError):
                continue
            self._records[document.document_id] = dict(item)

    def _reload(self) -> None:
        self._records = {}
        self._load()

    def _save(self) -> None:
        atomic_write_text(self.path, json.dumps({
            "version": self.VERSION,
            "documents": [
                self._records[key] for key in sorted(self._records)
            ],
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n")

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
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


def _mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, Mapping) else {}


def _sequence(value: object) -> tuple[str, ...]:
    return (
        tuple(str(item) for item in value)
        if isinstance(value, (list, tuple)) else ()
    )


def mapping_copy(value: Mapping[str, object]) -> dict[str, object]:
    return {
        str(key): (
            mapping_copy(item)
            if isinstance(item, Mapping)
            else list(item)
            if isinstance(item, list)
            else item
        )
        for key, item in value.items()
    }


__all__ = [
    "BusinessDocumentConflict",
    "BusinessDocumentPermissionError",
    "BusinessDocumentSchemaError",
    "BusinessDocumentStoreError",
    "LocalBusinessDocumentStore",
]
