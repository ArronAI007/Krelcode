"""Durable wait-record store."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from krelcode.contracts.waiting import WaitRecord, WaitRecordStatus


class WaitRecordStoreError(RuntimeError):
    pass


class LocalWaitRecordStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._records: dict[str, WaitRecord] = {}
        self._load()

    def create(self, record: WaitRecord) -> WaitRecord:
        with self._lock:
            self._records[record.wait_id] = record
            self._save()
            return record

    def get(self, wait_id: str) -> WaitRecord | None:
        with self._lock:
            return self._records.get(str(wait_id or ""))

    def find_by_token(self, resume_token: str) -> WaitRecord | None:
        token = str(resume_token or "").strip()
        if not token:
            return None
        with self._lock:
            for record in self._records.values():
                if (
                    record.status is WaitRecordStatus.PENDING
                    and record.resume_token == token
                ):
                    return record
        return None

    def find_pending(
        self,
        *,
        task_id: str = "",
        session_id: str = "",
    ) -> tuple[WaitRecord, ...]:
        with self._lock:
            return tuple(sorted((
                item for item in self._records.values()
                if item.status is WaitRecordStatus.PENDING
                and (not task_id or item.task_id == task_id)
                and (not session_id or item.session_id == session_id)
            ), key=lambda item: item.created_at))

    def list_all(self) -> tuple[WaitRecord, ...]:
        with self._lock:
            return tuple(sorted(
                self._records.values(),
                key=lambda item: item.created_at,
            ))

    def update(self, record: WaitRecord) -> WaitRecord:
        with self._lock:
            self._records[record.wait_id] = record
            self._save()
            return record

    def resolve(self, wait_id: str) -> WaitRecord | None:
        return self._transition(wait_id, WaitRecordStatus.RESOLVED)

    def expire(self, wait_id: str) -> WaitRecord | None:
        return self._transition(wait_id, WaitRecordStatus.EXPIRED)

    def cancel(self, wait_id: str) -> WaitRecord | None:
        return self._transition(wait_id, WaitRecordStatus.CANCELLED)

    def cancel_for_session(self, session_id: str) -> tuple[str, ...]:
        with self._lock:
            cancelled: list[str] = []
            for wait_id, current in tuple(self._records.items()):
                if (
                    current.status is WaitRecordStatus.PENDING
                    and current.session_id == str(session_id or "")
                ):
                    self._records[wait_id] = replace(
                        current,
                        status=WaitRecordStatus.CANCELLED,
                        resolved_at=time.time(),
                    )
                    cancelled.append(wait_id)
            if cancelled:
                self._save()
            return tuple(cancelled)

    def _transition(
        self,
        wait_id: str,
        status: WaitRecordStatus,
    ) -> WaitRecord | None:
        with self._lock:
            current = self._records.get(wait_id)
            if current is None:
                return None
            updated = replace(
                current,
                status=status,
                resolved_at=time.time(),
            )
            self._records[wait_id] = updated
            self._save()
            return updated

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise WaitRecordStoreError(
                f"读取 WaitRecord 索引失败: {exc}") from exc
        records = raw.get("waits") if isinstance(raw, Mapping) else None
        if not isinstance(records, list):
            return
        for item in records:
            if not isinstance(item, Mapping):
                continue
            try:
                record = WaitRecord.from_mapping(item)
            except (TypeError, ValueError):
                continue
            self._records[record.wait_id] = record

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": 1,
                    "waits": [
                        item.to_dict()
                        for item in sorted(
                            self._records.values(),
                            key=lambda value: value.created_at,
                        )
                    ],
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


__all__ = ["LocalWaitRecordStore", "WaitRecordStoreError"]
