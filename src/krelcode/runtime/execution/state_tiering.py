"""Hot, warm and cold runtime-state archive migration."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Mapping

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
    ) -> None:
        self.directory = Path(directory)
        self.policy = policy or StateTierPolicy()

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
            archived_at=float(str(record["archived_at"])),
        )

    def load(
        self,
        task_id: str,
    ) -> Mapping[str, object] | None:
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
                return raw
        return None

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
