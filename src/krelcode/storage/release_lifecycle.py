"""Append-only local release lifecycle ledger."""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping

from ..contracts.release_candidate import ReleaseCandidateRecord
from ..contracts.release_lifecycle import (
    ReleaseBatch,
    ReleaseLifecycleError,
    ReleaseStateTransition,
    ReleaseTargetAcknowledgement,
)


class LocalReleaseControlStore:
    """Persist content-light release snapshots and immutable transitions."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._candidates: dict[str, ReleaseCandidateRecord] = {}
        self._batches: dict[str, ReleaseBatch] = {}
        self._transitions: list[ReleaseStateTransition] = []
        self._acknowledgements: dict[
            tuple[str, str], ReleaseTargetAcknowledgement
        ] = {}
        self._load()

    def save_candidate(self, candidate: ReleaseCandidateRecord) -> None:
        with self._serialized():
            existing = self._candidates.get(candidate.candidate_id)
            if existing is not None:
                if existing.to_dict() == candidate.to_dict():
                    return
                raise ReleaseLifecycleError(
                    "Release candidate 已存在且内容不同")
            self._append_records(({
                "type": "release_candidate",
                "candidate": candidate.to_dict(),
            },))
            self._candidates[candidate.candidate_id] = candidate

    def save_batch(
        self,
        batch: ReleaseBatch,
        *,
        transition: ReleaseStateTransition | None = None,
        expected_updated_at: float | None = None,
    ) -> None:
        with self._serialized():
            existing = self._batches.get(batch.batch_id)
            if expected_updated_at is not None:
                if (
                    existing is None
                    or abs(existing.updated_at - expected_updated_at) > 1e-9
                ):
                    raise ReleaseLifecycleError(
                        "Release batch 状态已变化，拒绝覆盖")
            elif existing is not None:
                if existing.to_dict() != batch.to_dict():
                    raise ReleaseLifecycleError(
                        "Release batch 已存在且内容不同")
                return
            records: list[Mapping[str, object]] = [{
                "type": "release_batch",
                "batch": batch.to_dict(),
            }]
            if transition is not None:
                records.append({
                    "type": "release_transition",
                    "transition": transition.to_dict(),
                })
            self._append_records(tuple(records))
            self._batches[batch.batch_id] = batch
            if transition is not None:
                self._transitions.append(transition)

    def save_acknowledgement(
        self, acknowledgement: ReleaseTargetAcknowledgement
    ) -> None:
        with self._serialized():
            self._append_records(({
                "type": "release_target_ack",
                "acknowledgement": acknowledgement.to_dict(),
            },))
            self._acknowledgements[(
                acknowledgement.batch_id,
                acknowledgement.target_id,
            )] = acknowledgement

    def get_candidate(
        self, candidate_id: str
    ) -> ReleaseCandidateRecord | None:
        with self._lock:
            return self._candidates.get(str(candidate_id or ""))

    def get_batch(self, batch_id: str) -> ReleaseBatch | None:
        with self._lock:
            return self._batches.get(str(batch_id or ""))

    def list_candidates(self) -> tuple[ReleaseCandidateRecord, ...]:
        with self._lock:
            return tuple(sorted(
                self._candidates.values(),
                key=lambda item: (item.created_at, item.candidate_id),
            ))

    def list_batches(self) -> tuple[ReleaseBatch, ...]:
        with self._lock:
            return tuple(sorted(
                self._batches.values(),
                key=lambda item: (item.created_at, item.batch_id),
            ))

    def list_transitions(
        self, batch_id: str = ""
    ) -> tuple[ReleaseStateTransition, ...]:
        with self._lock:
            selected = str(batch_id or "")
            return tuple(
                item for item in self._transitions
                if not selected or item.batch_id == selected
            )

    def list_acknowledgements(
        self, batch_id: str = ""
    ) -> tuple[ReleaseTargetAcknowledgement, ...]:
        with self._lock:
            selected = str(batch_id or "")
            return tuple(sorted(
                (
                    item for item in self._acknowledgements.values()
                    if not selected or item.batch_id == selected
                ),
                key=lambda item: (item.observed_at, item.target_id),
            ))

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            lines = self.path.read_text(
                encoding="utf-8", errors="strict").splitlines()
        except (OSError, UnicodeError) as exc:
            raise ReleaseLifecycleError(
                f"读取 Release 控制账本失败: {exc}") from exc
        for line_number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ReleaseLifecycleError(
                    f"Release 控制账本第 {line_number} 行损坏: {exc}"
                ) from exc
            if not isinstance(record, Mapping):
                raise ReleaseLifecycleError(
                    f"Release 控制账本第 {line_number} 行不是 object")
            kind = str(record.get("type") or "")
            try:
                if kind == "release_candidate":
                    raw = record.get("candidate")
                    if not isinstance(raw, Mapping):
                        raise ValueError("candidate 缺失")
                    candidate = ReleaseCandidateRecord.from_mapping(raw)
                    self._candidates[candidate.candidate_id] = candidate
                elif kind == "release_batch":
                    raw = record.get("batch")
                    if not isinstance(raw, Mapping):
                        raise ValueError("batch 缺失")
                    batch = ReleaseBatch.from_mapping(raw)
                    self._batches[batch.batch_id] = batch
                elif kind == "release_transition":
                    raw = record.get("transition")
                    if not isinstance(raw, Mapping):
                        raise ValueError("transition 缺失")
                    self._transitions.append(
                        ReleaseStateTransition.from_mapping(raw))
                elif kind == "release_target_ack":
                    raw = record.get("acknowledgement")
                    if not isinstance(raw, Mapping):
                        raise ValueError("acknowledgement 缺失")
                    ack = ReleaseTargetAcknowledgement.from_mapping(raw)
                    self._acknowledgements[(ack.batch_id, ack.target_id)] = ack
                else:
                    raise ValueError(f"未知记录类型: {kind}")
            except (TypeError, ValueError) as exc:
                raise ReleaseLifecycleError(
                    f"Release 控制账本第 {line_number} 行无效: {exc}"
                ) from exc

    @contextmanager
    def _serialized(self) -> Iterator[None]:
        with self._lock:
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor = os.open(
                lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                try:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                except (ImportError, OSError):
                    pass
                self._reload()
                yield
            finally:
                try:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
                os.close(descriptor)

    def _reload(self) -> None:
        self._candidates = {}
        self._batches = {}
        self._transitions = []
        self._acknowledgements = {}
        self._load()

    def _append_records(
        self, records: tuple[Mapping[str, object], ...]
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = "".join(
            json.dumps(
                record,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ) + "\n"
            for record in records
        )
        descriptor = os.open(
            self.path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        try:
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(self.path, 0o600)
        except OSError as exc:
            raise ReleaseLifecycleError(
                f"写入 Release 控制账本失败: {exc}") from exc


__all__ = ["LocalReleaseControlStore"]
