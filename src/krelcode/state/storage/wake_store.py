"""Durable Wake Inbox for messages, timers and business events."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from krelcode.contracts.waiting import WakeEvent, WakeStatus


class WakeInboxError(RuntimeError):
    pass


class WakeInboxConflict(WakeInboxError):
    """The same event id was reused with different content."""


class LocalWakeInbox:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._events: dict[str, WakeEvent] = {}
        self._load()

    def enqueue(self, event: WakeEvent) -> WakeEvent:
        with self._lock:
            existing = self._events.get(event.event_id)
            if existing is not None:
                if existing.content_digest != event.content_digest:
                    raise WakeInboxConflict(
                        f"WakeEvent id 冲突: {event.event_id}")
                return existing
            self._events[event.event_id] = event
            self._save()
            return event

    def get(self, event_id: str) -> WakeEvent | None:
        with self._lock:
            return self._events.get(str(event_id or ""))

    def find_pending(self) -> tuple[WakeEvent, ...]:
        with self._lock:
            return tuple(sorted(
                (
                    item for item in self._events.values()
                    if item.status is WakeStatus.PENDING
                ),
                key=lambda item: item.created_at,
            ))

    def mark_delivered(self, event_id: str) -> WakeEvent | None:
        return self._transition(event_id, WakeStatus.DELIVERED)

    def mark_rejected(self, event_id: str) -> WakeEvent | None:
        return self._transition(event_id, WakeStatus.REJECTED)

    def cancel_for_session(self, session_id: str) -> tuple[str, ...]:
        with self._lock:
            cancelled: list[str] = []
            for event_id, current in tuple(self._events.items()):
                if (
                    current.status is WakeStatus.PENDING
                    and current.session_id == str(session_id or "")
                ):
                    self._events[event_id] = replace(
                        current,
                        status=WakeStatus.REJECTED,
                        delivered_at=time.time(),
                    )
                    cancelled.append(event_id)
            if cancelled:
                self._save()
            return tuple(cancelled)

    def _transition(
        self,
        event_id: str,
        status: WakeStatus,
    ) -> WakeEvent | None:
        with self._lock:
            current = self._events.get(event_id)
            if current is None:
                return None
            updated = replace(
                current,
                status=status,
                delivered_at=time.time(),
            )
            self._events[event_id] = updated
            self._save()
            return updated

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise WakeInboxError(f"读取 Wake Inbox 失败: {exc}") from exc
        events = raw.get("events") if isinstance(raw, Mapping) else None
        if not isinstance(events, list):
            return
        for item in events:
            if not isinstance(item, Mapping):
                continue
            try:
                event = WakeEvent.from_mapping(item)
            except (TypeError, ValueError):
                continue
            self._events[event.event_id] = event

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {
                    "version": 1,
                    "events": [
                        item.to_dict()
                        for item in sorted(
                            self._events.values(),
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


__all__ = ["LocalWakeInbox", "WakeInboxConflict", "WakeInboxError"]
