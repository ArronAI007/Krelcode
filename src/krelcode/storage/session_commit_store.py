"""Atomic local Session commit envelopes and monotonic sequences."""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping
from uuid import uuid4

from ..contracts.session_commit import (
    SessionCommitEnvelope,
    SessionCommitEnvelopeStatus,
    SessionCommitRequest,
)
from ..core.durable_files import atomic_write_text


class SessionCommitStoreError(RuntimeError):
    pass


class SessionCommitRequestConflict(SessionCommitStoreError):
    pass


class LocalSessionCommitStore:
    VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._next_sequences: dict[str, int] = {}
        self._envelopes: dict[str, SessionCommitEnvelope] = {}
        self._load()

    @contextmanager
    def locked(self, session_id: str) -> Iterator[None]:
        session = str(session_id or "").strip()
        if not session:
            raise ValueError("Session commit lock 缺少 session_id")
        with self._file_lock(f"session-{session}.lock"):
            yield

    def prepare(
        self,
        request: SessionCommitRequest,
    ) -> SessionCommitEnvelope:
        self._reload()
        existing = self.find_request(
            request.session_id, request.request_id)
        proposed = SessionCommitEnvelope(
            envelope_id=f"session-envelope-{uuid4().hex[:20]}",
            session_id=request.session_id,
            session_sequence=self._next_sequence(request.session_id),
            request=request,
        )
        if existing is not None:
            if existing.digest != proposed.digest:
                raise SessionCommitRequestConflict(
                    "同一 Session request_id 对应了不同 write set: "
                    f"{request.request_id}")
            return existing
        self._next_sequences[request.session_id] = (
            proposed.session_sequence + 1)
        self._envelopes[proposed.envelope_id] = proposed
        self._save()
        return proposed

    def get(self, envelope_id: str) -> SessionCommitEnvelope | None:
        self._reload()
        return self._envelopes.get(str(envelope_id or ""))

    def find_request(
        self,
        session_id: str,
        request_id: str,
    ) -> SessionCommitEnvelope | None:
        self._reload()
        for envelope in sorted(
            self._envelopes.values(),
            key=lambda item: item.session_sequence,
        ):
            if (
                envelope.session_id == session_id
                and envelope.request.request_id == request_id
            ):
                return envelope
        return None

    def list_unfinished(
        self,
        session_id: str = "",
    ) -> tuple[SessionCommitEnvelope, ...]:
        self._reload()
        return tuple(
            envelope for envelope in sorted(
                self._envelopes.values(),
                key=lambda item: (
                    item.created_at,
                    item.session_id,
                    item.session_sequence,
                ),
            )
            if SessionCommitEnvelopeStatus(envelope.status).unfinished
            and (not session_id or envelope.session_id == session_id)
        )

    def list_all(
        self,
        session_id: str = "",
    ) -> tuple[SessionCommitEnvelope, ...]:
        self._reload()
        return tuple(
            envelope for envelope in sorted(
                self._envelopes.values(),
                key=lambda item: (
                    item.session_id,
                    item.session_sequence,
                ),
            )
            if not session_id or envelope.session_id == session_id
        )

    def put(
        self,
        envelope: SessionCommitEnvelope,
    ) -> SessionCommitEnvelope:
        self._reload()
        existing = self._envelopes.get(envelope.envelope_id)
        if (
            existing is not None
            and (
                existing.session_id != envelope.session_id
                or existing.session_sequence != envelope.session_sequence
                or existing.digest != envelope.digest
            )
        ):
            raise SessionCommitStoreError(
                f"Envelope identity 冲突: {envelope.envelope_id}")
        self._envelopes[envelope.envelope_id] = envelope
        self._next_sequences[envelope.session_id] = max(
            self._next_sequences.get(envelope.session_id, 1),
            envelope.session_sequence + 1,
        )
        self._save()
        return envelope

    def _next_sequence(self, session_id: str) -> int:
        return max(1, self._next_sequences.get(session_id, 1))

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionCommitStoreError(
                f"读取 Session Commit Envelope 失败: {exc}") from exc
        sessions = raw.get("sessions") if isinstance(raw, Mapping) else None
        if not isinstance(sessions, Mapping):
            return
        for session_id, payload in sessions.items():
            if not isinstance(payload, Mapping):
                continue
            resolved_session = str(session_id or "")
            self._next_sequences[resolved_session] = max(1, int(str(
                payload.get("next_sequence") or 1)))
            values = payload.get("envelopes")
            if not isinstance(values, list):
                continue
            for item in values:
                if not isinstance(item, Mapping):
                    continue
                try:
                    envelope = SessionCommitEnvelope.from_dict(item)
                except (TypeError, ValueError):
                    continue
                self._envelopes[envelope.envelope_id] = envelope
                self._next_sequences[resolved_session] = max(
                    self._next_sequences[resolved_session],
                    envelope.session_sequence + 1,
                )

    def _reload(self) -> None:
        self._next_sequences = {}
        self._envelopes = {}
        self._load()

    def _save(self) -> None:
        sessions: dict[str, dict[str, object]] = {}
        for session_id in sorted({
            *self._next_sequences,
            *(item.session_id for item in self._envelopes.values()),
        }):
            sessions[session_id] = {
                "next_sequence": max(
                    1, self._next_sequences.get(session_id, 1)),
                "envelopes": [
                    envelope.to_dict()
                    for envelope in sorted(
                        (
                            item for item in self._envelopes.values()
                            if item.session_id == session_id
                        ),
                        key=lambda item: item.session_sequence,
                    )
                ],
            }
        atomic_write_text(self.path, json.dumps({
            "version": self.VERSION,
            "sessions": sessions,
        }, ensure_ascii=False, sort_keys=True, default=str) + "\n")

    @contextmanager
    def _file_lock(self, name: str) -> Iterator[None]:
        lock_path = self.path.with_name(self.path.name + f".{name}")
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


__all__ = [
    "LocalSessionCommitStore",
    "SessionCommitRequestConflict",
    "SessionCommitStoreError",
]
