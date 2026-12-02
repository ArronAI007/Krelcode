"""Atomic local journal for cross-store prepare/commit recovery."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping

from ..contracts.durable_commit import (
    DurableCommitRecord,
    DurableCommitStatus,
)
from ..core.durable_files import atomic_write_text


class DurableCommitStoreError(RuntimeError):
    pass


class LocalDurableCommitStore:
    VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._records: dict[str, DurableCommitRecord] = {}
        self._load()

    def put(self, record: DurableCommitRecord) -> DurableCommitRecord:
        with self._file_lock():
            self._reload()
            self._records[record.transaction_id] = record
            self._save()
            return record

    def get(self, transaction_id: str) -> DurableCommitRecord | None:
        self._reload()
        return self._records.get(str(transaction_id or ""))

    def list_pending(self) -> tuple[DurableCommitRecord, ...]:
        self._reload()
        return tuple(sorted(
            (
                record for record in self._records.values()
                if DurableCommitStatus(record.status).pending
            ),
            key=lambda item: (item.created_at, item.transaction_id),
        ))

    def list_all(self) -> tuple[DurableCommitRecord, ...]:
        self._reload()
        return tuple(sorted(
            self._records.values(),
            key=lambda item: (item.created_at, item.transaction_id),
        ))

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise DurableCommitStoreError(
                f"读取 Commit Journal 失败: {exc}") from exc
        values = raw.get("transactions") if isinstance(raw, Mapping) else None
        if not isinstance(values, list):
            return
        for item in values:
            if not isinstance(item, Mapping):
                continue
            try:
                record = DurableCommitRecord.from_dict(item)
            except (TypeError, ValueError):
                continue
            self._records[record.transaction_id] = record

    def _reload(self) -> None:
        self._records = {}
        self._load()

    def _save(self) -> None:
        atomic_write_text(self.path, json.dumps({
            "version": self.VERSION,
            "transactions": [
                record.to_dict()
                for record in sorted(
                    self._records.values(),
                    key=lambda item: (
                        item.created_at, item.transaction_id),
                )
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


__all__ = ["DurableCommitStoreError", "LocalDurableCommitStore"]
