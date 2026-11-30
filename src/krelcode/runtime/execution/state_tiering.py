"""Hot, warm and cold runtime-state archive migration."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Callable, Mapping

from ...contracts.durable_execution import (
    StateTemperature,
    StateTierMigrationResult,
    StateTierPolicy,
)
from ...core.durable_files import atomic_write_text, fsync_directory


class LocalStateTierManager:
    def __init__(
        self,
        directory: Path,
        *,
        policy: StateTierPolicy | None = None,
        metrics_store: object | None = None,
        cost_model: object | None = None,
    ) -> None:
        self.directory = Path(directory)
        self.policy = policy or StateTierPolicy()
        self.metrics_store = metrics_store
        self.cost_model = cost_model

    def classify(
        self,
        *,
        terminal: bool,
        updated_at: float,
    ) -> StateTemperature:
        return self.policy.classify(
            terminal=terminal,
            updated_at=updated_at,
        )

    def archive(
        self,
        task_id: str,
        *,
        terminal: bool,
        updated_at: float,
        state_payload: Mapping[str, object],
        pointer_payload: Mapping[str, object] | None = None,
        metadata: Mapping[str, object] | None = None,
        pointer_switch: Callable[
            [StateTierMigrationResult], object] | None = None,
        hot_delete: Callable[[], bool] | None = None,
    ) -> StateTierMigrationResult:
        temperature = self.classify(
            terminal=terminal,
            updated_at=updated_at,
        )
        if temperature is StateTemperature.HOT:
            return StateTierMigrationResult(
                task_id=task_id,
                temperature=temperature,
            )
        record = {
            "version": 1,
            "task_id": task_id,
            "temperature": temperature.value,
            "archived_at": time.time(),
            "updated_at": updated_at,
            "state": dict(state_payload),
            "pointer": dict(pointer_payload or {}),
            "metadata": dict(metadata or {}),
        }
        encoded = json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        safe_task = _safe_id(task_id)
        path = (
            self.directory / temperature.value
            / "tasks" / safe_task / "archive.json"
        )
        atomic_write_text(path, encoded + "\n")
        verified = self._verify_archive(path, digest)
        if not verified:
            self._event(
                "migration_failed",
                task_id,
                size_bytes=len(encoded.encode("utf-8")),
                metadata={"archive_path": str(path)},
            )
            raise RuntimeError("State Tier Archive Digest 校验失败")
        provisional = StateTierMigrationResult(
            task_id=task_id,
            temperature=temperature,
            archive_path=str(path),
            digest=digest,
            verified=True,
            archived_at=float(str(record["archived_at"])),
        )
        pointer_switched = False
        if callable(pointer_switch):
            pointer_switch(provisional)
            pointer_switched = True
        hot_deleted = False
        if callable(hot_delete):
            hot_deleted = bool(hot_delete())
        self._event(
            "migration_verified",
            task_id,
            size_bytes=len(encoded.encode("utf-8")),
            metadata={
                "archive_path": str(path),
                "pointer_switched": pointer_switched,
                "hot_deleted": hot_deleted,
            },
        )
        self._event(
            "archived",
            task_id,
            size_bytes=len(encoded.encode("utf-8")),
            metadata={"archive_path": str(path)},
        )
        self._append_catalog({
            "task_id": task_id,
            "temperature": temperature.value,
            "archive_path": str(path),
            "digest": digest,
            "archived_at": record["archived_at"],
        })
        return StateTierMigrationResult(
            task_id=task_id,
            temperature=temperature,
            archive_path=str(path),
            digest=digest,
            verified=True,
            pointer_switched=pointer_switched,
            hot_deleted=hot_deleted,
            archived_at=float(str(record["archived_at"])),
        )

    def load(
        self,
        task_id: str,
    ) -> Mapping[str, object] | None:
        started = time.perf_counter()
        safe_task = _safe_id(task_id)
        for temperature in (
            StateTemperature.WARM,
            StateTemperature.COLD,
        ):
            path = (
                self.directory / temperature.value
                / "tasks" / safe_task / "archive.json"
            )
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, Mapping):
                expected = str(raw.get("digest") or "")
                actual = hashlib.sha256(json.dumps(
                    {key: value for key, value in raw.items()
                     if key != "digest"},
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ).encode("utf-8")).hexdigest()
                if expected and actual != expected:
                    self._event(
                        "contamination",
                        task_id,
                        metadata={"archive_path": str(path)},
                    )
                    continue
                self._event(
                    "archive_hit",
                    task_id,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    metadata={"archive_path": str(path)},
                )
                self._event(
                    "restored",
                    task_id,
                    size_bytes=path.stat().st_size,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    metadata={"archive_path": str(path)},
                )
                return raw
        self._event("archive_miss", task_id)
        return None

    def _verify_archive(self, path: Path, digest: str) -> bool:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(raw, Mapping):
            return False
        encoded = json.dumps(
            raw,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest() == digest

    def _event(
        self,
        event_type: str,
        task_id: str,
        *,
        size_bytes: int = 0,
        duration_ms: float = 0.0,
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        recorder = getattr(self.metrics_store, "record", None)
        if not callable(recorder):
            return
        try:
            from ...contracts.storage_lifecycle import (
                StorageCostModel,
                StorageLifecycleEvent,
                StorageObjectKind,
            )

            cost_model = (
                self.cost_model
                if isinstance(self.cost_model, StorageCostModel)
                else StorageCostModel()
            )
            estimate = cost_model.estimate(
                size_bytes=size_bytes,
                restore_required=event_type == "restored",
            )
            recorder(StorageLifecycleEvent(
                event_type=event_type,
                object_kind=StorageObjectKind.STATE_TIER,
                object_id=task_id,
                size_bytes=size_bytes,
                duration_ms=duration_ms,
                cost=estimate.total,
                metadata={
                    "task_id": task_id,
                    **dict(metadata or {}),
                },
            ))
        except Exception:
            pass

    def _append_catalog(self, record: Mapping[str, object]) -> None:
        path = self.directory / "catalog.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(
                record,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        fsync_directory(path.parent)


def _safe_id(task_id: str) -> str:
    text = str(task_id or "")
    readable = "".join(
        char if char.isalnum() or char in {"-", "_"} else "_"
        for char in text
    )[:80]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"{readable or 'task'}-{digest}"


__all__ = ["LocalStateTierManager"]
