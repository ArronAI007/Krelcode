"""Durable external-event inbox independent of a live Environment."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

from krelcode.contracts.external_event import ExternalEvent


class ExternalEventInboxError(RuntimeError):
    pass


class LocalExternalEventInbox:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._events: dict[str, dict[str, object]] = {}
        self._load()

    def append(self, event: ExternalEvent) -> str:
        event_id = event.event_id or f"event-{uuid.uuid4().hex[:16]}"
        with self._lock:
            self._events[event_id] = {
                "event": ExternalEvent(
                    event_id=event_id,
                    event_type=event.event_type,
                    resume_token=event.resume_token,
                    payload=event.payload,
                    created_at=event.created_at,
                    metadata=event.metadata,
                ).as_record(),
                "consumed_at": None,
            }
            self._save()
        return event_id

    def next_pending(
        self,
        *,
        resume_token: str = "",
        event_type: str = "",
    ) -> ExternalEvent | None:
        token = str(resume_token or "").strip()
        kind = str(event_type or "").strip()
        with self._lock:
            candidates = sorted(
                self._events.items(),
                key=lambda item: _event_created_at(item[1]),
            )
            for event_id, item in candidates:
                raw = item.get("event")
                if item.get("consumed_at") is not None:
                    continue
                if not isinstance(raw, dict):
                    continue
                event = ExternalEvent.from_mapping(raw)
                if token and event.resume_token != token:
                    continue
                if kind and event.event_type != kind:
                    continue
                return event
        return None

    def consume(self, event_id: str) -> bool:
        with self._lock:
            item = self._events.get(event_id)
            if item is None or item.get("consumed_at") is not None:
                return False
            item["consumed_at"] = time.time()
            self._save()
            return True

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise ExternalEventInboxError(
                f"读取 ExternalEventInbox 失败: {exc}") from exc
        events = raw.get("events") if isinstance(raw, dict) else None
        if isinstance(events, dict):
            self._events = {
                str(key): dict(value)
                for key, value in events.items()
                if isinstance(value, dict)
            }

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(
                {"version": 1, "events": self._events},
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


def _event_created_at(item: dict[str, object]) -> float:
    raw = item.get("event")
    if not isinstance(raw, dict):
        return 0.0
    try:
        return float(str(raw.get("created_at") or 0))
    except (TypeError, ValueError):
        return 0.0


__all__ = ["ExternalEventInboxError", "LocalExternalEventInbox"]
