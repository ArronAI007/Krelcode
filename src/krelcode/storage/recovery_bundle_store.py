"""Immutable task recovery bundles attached to checkpoints."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Mapping

from ..contracts.runtime import TaskRecoveryBundle
from ..contracts.task_lifecycle import TaskContinuation, TaskEventCursor
from ..core.durable_files import atomic_write_text


class RecoveryBundleStoreError(RuntimeError):
    pass


class LocalTaskRecoveryBundleStore:
    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.RLock()

    def record(self, bundle: TaskRecoveryBundle) -> TaskRecoveryBundle:
        with self._lock:
            safe = _safe_id(bundle.bundle_id)
            if not safe:
                raise RecoveryBundleStoreError("bundle_id 非法")
            path = self.directory / f"{safe}.json"
            if path.is_file():
                existing = self.load(bundle.bundle_id)
                if existing is not None and existing.digest != bundle.digest:
                    raise RecoveryBundleStoreError(
                        f"Recovery Bundle 不可变冲突: {bundle.bundle_id}")
                if existing is not None:
                    return existing
            atomic_write_text(
                path,
                json.dumps(
                    bundle.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                    default=str,
                ) + "\n",
            )
            return bundle

    def load(self, bundle_id: str) -> TaskRecoveryBundle | None:
        safe = _safe_id(bundle_id)
        if not safe:
            return None
        path = self.directory / f"{safe}.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as exc:
            raise RecoveryBundleStoreError(
                f"Recovery Bundle 读取失败: {exc}") from exc
        if not isinstance(raw, Mapping):
            raise RecoveryBundleStoreError("Recovery Bundle 格式非法")
        side_effect_statuses = raw.get("side_effect_statuses")
        state_payload = raw.get("state_payload")
        try:
            continuation_raw = raw.get("continuation")
            bundle = TaskRecoveryBundle(
                bundle_id=str(raw.get("bundle_id") or ""),
                task_id=str(raw.get("task_id") or ""),
                checkpoint_id=str(raw.get("checkpoint_id") or ""),
                state_sequence=int(str(
                    raw.get("state_sequence") or 0)),
                event_cursor=TaskEventCursor.from_mapping(
                    raw.get("event_cursor")),
                task_status=str(raw.get("task_status") or "interrupted"),
                continuation=(
                    TaskContinuation.from_mapping(continuation_raw)
                    if isinstance(continuation_raw, Mapping) else None
                ),
                side_effect_statuses=tuple(
                    item for item in (
                        side_effect_statuses
                        if isinstance(side_effect_statuses, list)
                        else ()
                    )
                    if isinstance(item, Mapping)
                ),
                workspace_generation=int(str(
                    raw.get("workspace_generation") or 0)),
                workspace_snapshot_id=str(
                    raw.get("workspace_snapshot_id") or ""),
                environment_digest=str(
                    raw.get("environment_digest") or ""),
                recovery_policy_version=str(
                    raw.get("recovery_policy_version") or "1"),
                state_payload=(
                    dict(state_payload)
                    if isinstance(state_payload, Mapping) else {}
                ),
                created_at=float(str(raw.get("created_at") or 0.0)),
            )
        except (TypeError, ValueError) as exc:
            raise RecoveryBundleStoreError(
                "Recovery Bundle 内容非法") from exc
        expected = str(raw.get("digest") or "")
        if expected and expected != bundle.digest:
            raise RecoveryBundleStoreError(
                f"Recovery Bundle Digest 不匹配: {bundle_id}")
        return bundle

    def latest_for_checkpoint(
        self,
        task_id: str,
        checkpoint_id: str,
    ) -> TaskRecoveryBundle | None:
        if not self.directory.is_dir():
            return None
        candidates: list[TaskRecoveryBundle] = []
        for path in self.directory.glob("*.json"):
            try:
                bundle = self.load(path.stem)
            except RecoveryBundleStoreError:
                continue
            if bundle is None:
                continue
            if (
                bundle.task_id == str(task_id or "")
                and bundle.checkpoint_id == str(checkpoint_id or "")
            ):
                candidates.append(bundle)
        return max(
            candidates,
            key=lambda item: (item.state_sequence, item.created_at),
        ) if candidates else None


def _safe_id(value: str) -> str:
    text = str(value or "")
    if not text or any(
        char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        "0123456789-_"
        for char in text
    ):
        return ""
    return text


__all__ = [
    "LocalTaskRecoveryBundleStore",
    "RecoveryBundleStoreError",
]
