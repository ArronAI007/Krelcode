"""Durable logical-session to workspace/environment affinity mapping."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Mapping

from krelcode.contracts.workspace_lifecycle import SessionAffinity


class SessionAffinityStoreError(RuntimeError):
    pass


class LocalSessionAffinityStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._records: dict[str, SessionAffinity] = {}
        self._load()

    def get(self, session_id: str) -> SessionAffinity | None:
        with self._lock:
            return self._records.get(str(session_id or ""))

    def put(self, affinity: SessionAffinity) -> SessionAffinity:
        with self._lock:
            self._records[affinity.session_id] = affinity
            self._save()
            return affinity

    def clear_active(self, session_id: str) -> SessionAffinity | None:
        with self._lock:
            current = self._records.get(session_id)
            if current is None:
                return None
            updated = SessionAffinity.from_mapping({
                **current.to_dict(),
                "active_environment_id": "",
                "active_environment_lease_id": "",
                "active_workspace_lease_id": "",
            })
            self._records[session_id] = updated
            self._save()
            return updated

    def all(self) -> tuple[SessionAffinity, ...]:
        with self._lock:
            return tuple(
                sorted(self._records.values(), key=lambda item: item.session_id)
            )

    def clear_all_active(self) -> tuple[str, ...]:
        with self._lock:
            cleared: list[str] = []
            for session_id, current in tuple(self._records.items()):
                if not any((
                    current.active_environment_id,
                    current.active_environment_lease_id,
                    current.active_workspace_lease_id,
                )):
                    continue
                self._records[session_id] = SessionAffinity.from_mapping({
                    **current.to_dict(),
                    "active_environment_id": "",
                    "active_environment_lease_id": "",
                    "active_workspace_lease_id": "",
                })
                cleared.append(session_id)
            if cleared:
                self._save()
            return tuple(cleared)

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionAffinityStoreError(
                f"读取 SessionAffinity 索引失败: {exc}") from exc
        records = raw.get("sessions") if isinstance(raw, Mapping) else None
        if not isinstance(records, list):
            return
        for item in records:
            if not isinstance(item, Mapping):
                continue
            try:
                affinity = SessionAffinity.from_mapping(item)
            except (TypeError, ValueError):
                continue
            self._records[affinity.session_id] = affinity

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": 1,
                    "sessions": [
                        item.to_dict()
                        for item in sorted(
                            self._records.values(),
                            key=lambda value: value.session_id,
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


__all__ = [
    "LocalSessionAffinityStore",
    "SessionAffinityStoreError",
]
